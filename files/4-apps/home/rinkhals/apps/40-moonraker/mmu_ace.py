# Example Component
#
# Copyright (C) 2021  Eric Callahan <arksine.code@gmail.com>
#
# This file may be distributed under the terms of the GNU GPLv3 license.
import argparse
import filecmp
import json
import ast
import logging
import inspect
import os
import asyncio
import shutil
import string
import sys
import time
import traceback
import tempfile

from collections import OrderedDict
from dataclasses import dataclass, asdict
from enum import Enum
from types import NoneType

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
    Coroutine,
    Type,
    Tuple
)

# Import at runtime for actual use
from ..common import WebRequest, APITransport, RequestType
from .mmu_ace_spool_store import MmuAceSpoolStore
from .mmu_ace_sku import SkuFormat, parse_sku_id_formats
from .mmu_ace_spool_matcher import MmuAceSpoolMatcher, SpoolmanUnavailable
from .mmu_ace_gkapi import ExtSpoolInfo, ExtSpoolMaterial, GkapiRpcClient, GkapiRpcError

if TYPE_CHECKING:
    FlexCallback = Callable[..., Optional[Coroutine]]
    SubCallback = Callable[[Dict[str, Dict[str, Any]], float], Optional[Coroutine]]
    _T = TypeVar("_T")


    from ..utils import Sentinel
    from ..confighelper import ConfigHelper
    from ..server import Server
    from .kobra import Kobra
    from .http_client import HttpClient, HttpResponse
    from .klippy_apis import KlippyAPI
    from .klippy_connection import KlippyConnection
else:
    _T = Any
    FlexCallback = Any
    SubCallback = Any

    class Sentinel(Enum):
        MISSING = object()

    ConfigHelper = Any
    Server = Any
    Kobra = Any
    HttpClient = Any
    HttpResponse = Any
    KlippyAPI = Any
    KlippyConnection = Any

@dataclass
class ActiveFilamentStatus:
    empty: bool  # True if no filament loaded, False if loaded
    vendor: str = ""
    manufacturer: str = ""  # Alias for vendor (Fluidd might read this)
    material: str = ""
    color: str = ""
    # Happy Hare 4.2's active_filament keys. HH publishes the bypass filament
    # here (it has no gate-map row), and frontends are told to read it when
    # gate == -2. Always present, so the field keeps one shape in both modes.
    filament_name: str = ""
    spool_id: int = -1
    temperature: int = -1
    td: Optional[float] = None

@dataclass(frozen=True)
class BypassFilament:
    """What the external spool holds: Happy Hare 4.2's bypass_filament."""
    filament_name: str = ""
    material: str = ""
    vendor: str = ""
    color: str = ""  # RRGGBBAA, as the gate colours
    spool_id: int = -1
    temperature: int = -1

    @property
    def known(self) -> bool:
        return self != NO_BYPASS_FILAMENT

    @classmethod
    def from_ext_filament(cls, data: Any) -> "BypassFilament":
        """The printer's own setting, {"type": "PLA", "color": [r, g, b]}."""
        if not isinstance(data, dict):
            return NO_BYPASS_FILAMENT
        material = str(data.get("type") or "").strip()
        rgb = data.get("color")
        color = ""
        if (isinstance(rgb, list) and len(rgb) >= 3
                and all(isinstance(c, int) and 0 <= c <= 255 for c in rgb[:3])):
            color = rgba_to_hex(rgb_to_rgba(rgb[:3]))
        return cls(filament_name=material, material=material, color=color)

NO_BYPASS_FILAMENT = BypassFilament()

@dataclass
class MmuEncoderStatus:
    encoder_pos: int
    enabled: bool
    desired_headroom: int
    detection_length: int
    detection_mode: int
    flow_rate: int

@dataclass
class MmuUnitStatus:
    name: str
    vendor: str
    version: str
    num_gates: int
    first_gate: int
    selector_type: str
    variable_rotation_distances: bool
    variable_bowden_lengths: bool
    require_bowden_move: bool
    filament_always_gripped: bool
    has_bypass: bool
    multi_gear: bool
    # Any gate can be preloaded or ejected, not only the selected one: the ACE
    # unwinds any slot. Fluidd 1.38 greys those actions out without it.
    can_crossload: bool = True
    # Dryer Status
    dryer_status: str = "stop"  # "stop", "drying", "heater_err"
    dryer_temp: int = 0
    dryer_target_temp: int = 0
    dryer_remaining: int = 0  # minutes
    dryer_humidity: int = 0

@dataclass
class MmuMachineStatus:
    num_units: int
    unit_0: MmuUnitStatus
    unit_1: MmuUnitStatus
    unit_2: MmuUnitStatus
    unit_3: MmuUnitStatus

@dataclass
class MmuToolStatus:
    material: str
    temp: int
    name: str
    in_use: bool

@dataclass
class MmuSlicerToolMapStatus:
    tools: List[MmuToolStatus]

@dataclass
class MmuStatus:
    enabled: bool
    encoder: Optional[MmuEncoderStatus]
    num_gates: int
    print_state: str
    is_paused: bool
    is_homed: bool
    unit: int
    gate: int
    tool: int
    active_filament: ActiveFilamentStatus
    num_toolchanges: int
    last_tool: int
    next_tool: int
    toolchange_purge_volume: int
    last_toolchange: str
    operation: str
    filament: str
    filament_position: int
    filament_pos: int
    filament_direction: int
    ttg_map: List[int]
    endless_spool_groups: List[int]
    gate_status: List[int]
    gate_filament_name: List[str]
    gate_material: List[str]
    gate_color: List[str]
    gate_temperature: List[int]
    gate_temperature_min: List[int]  # Min safe temperature per gate from RFID
    gate_temperature_max: List[int]  # Max recommended temperature per gate from RFID
    gate_spool_id: List[int]
    gate_speed_override: List[int]
    gate_vendor: List[str]
    slicer_tool_map: MmuSlicerToolMapStatus
    action: str
    has_bypass: bool
    sync_drive: bool
    sync_feedback_enabled: bool
    clog_detection_enabled: bool
    endless_spool_enabled: bool
    reason_for_pause: str
    extruder_filament_remaining: int
    spoolman_support: str
    sensors: Dict[str, bool]
    espooler_active: str
    servo: str
    grip: str

@dataclass
class MmuAceStatus:
    mmu: MmuStatus
    mmu_machine: MmuMachineStatus

# Happy Hare's settings macro. Mainsail's Tool Mapping dialog reads
# automap_strategy from it with no fallback, so without it the dialog throws
# and never opens (#239). Rinkhals never automaps (MMU_SLICER_TOOL_MAP
# SKIP_AUTOMAP is a no-op), so the strategy is "none", which also hides the
# dialog's skip-automap toggle.
# kobra.py lists the object under the same name (tests check both match).
MMU_SOFTWARE_VARS_OBJECT = "gcode_macro _MMU_SOFTWARE_VARS"
MMU_SOFTWARE_VARS_STATUS = {
    MMU_SOFTWARE_VARS_OBJECT: {"automap_strategy": "none"},
}

GATE_UNKNOWN = -1
GATE_EMPTY = 0
GATE_AVAILABLE = 1 # Available to load from either buffer or spool
GATE_AVAILABLE_FROM_BUFFER = 2

class MmuAceGate:
    index: int
    status: int = GATE_EMPTY
    filament_name: str = "Unknown"
    material: str = "Unknown"
    color: List[int] | None = None # rgba [0, 0, 0, 0]
    temperature: int = -1  # Default/display temperature (uses min from RFID or material default)
    temperature_min: int = -1  # Minimum safe temperature from RFID
    temperature_max: int = -1  # Maximum recommended temperature from RFID
    spool_id: int = -1
    speed_override: int = -1
    rfid: int = 1 # 1 = no rfid 2 = rfid, if rfid = 2 not update possible
    source: int = -1
    # Parsed SKU information
    sku: str = ""
    vendor: str = ""
    series: str = ""
    color_name: str = ""

class MmuAceUnit:
    id: int
    name: str
    status: str
    temp: int
    humidity: int
    dryer: dict
    gates: List[MmuAceGate]

    def __init__(self, id: int, name: str):
        self.id = id
        self.name = name
        self.gates = [
            MmuAceGate(),
            MmuAceGate(),
            MmuAceGate(),
            MmuAceGate()
        ]

    def get_gates(self):
        return  self.gates

class MmuAceTool:
    material: str = "Unknown"
    temp: int = -1
    name: str = "Unknown"
    in_use: bool = False

class MmuAcePrintState(Enum):
    UNKNOWN = 'unknown'
    STARTED = 'started'
    PRINTING = 'printing'
    PAUSE_LOCKED = 'pause_locked'
    PAUSED = 'paused'

UNIT_UNKNOWN = -1

TOOL_GATE_UNKNOWN = -1
TOOL_GATE_BYPASS = -2

# Answer to gate, tool-map and spool edits while the external spool is in use.
GATE_EDIT_HINT = "Gate and tool-map edits apply to the ACE; set the external spool in Spoolman."

# Where the printer keeps the external spool's material and colour, as set on
# its screen: {"type": "PLA", "color": [r, g, b]}. Written by gkapi; read here
# only, since gkapi keeps its own copy in memory and never re-reads it.
EXT_FILAMENT_PATH = "/useremain/dev/ext_filament"

# Maximum tools for memory management (prevents unbounded list growth)
MAX_TOOLS = 32  # Reasonable limit for multi-material printing

# ACE auto-feed defaults (issue #464). Tuned for the ACE Pro tube length on
# Kobra 3 Combo; ACE v1 and other K-series tube lengths may need different
# values. Promote to moonraker config once we have more hardware data points.
ACE_AUTO_FEED_LENGTH_MM = 80
ACE_AUTO_FEED_SPEED_MM_S = 25

# print_stats.state values that mean "this print isn't going to happen". The
# auto-feed poller treats any of these as a signal to abandon waiting rather
# than burn through its full heat-up timeout after a user cancel or error.
ACE_AUTO_FEED_DEAD_PRINT_STATES = frozenset({
    "cancelled", "complete", "error", "standby"
})

# Standard gcode directory used by the Anycubic firmware. The metadata
# pre-processor appends a "; referenced_tools = N,M,..." trailer to every
# processed file at this location.
ACE_GCODE_DIR = "/userdata/app/gk/printer_data/gcodes"

# How much of the file's tail to scan when looking for the trailer. The
# trailer is the last line, so a small window is enough. Avoids reading
# multi-MB gcode files when we only need ~50 bytes.
ACE_REFERENCED_TOOLS_TAIL_BYTES = 4096


def _read_referenced_tools(gcode_path):
    """Return the 0-indexed list of slicer tools referenced by a gcode file.

    mmu_ace_metadata.process_file appends a "; referenced_tools = N,M,..."
    comment to every file it processes during upload. Reading the file's tail
    lets patch_print_data know which tools the slicer actually uses without
    re-parsing the whole gcode body.

    Returns the parsed list of ints, or None if the trailer is missing,
    malformed, or the file can't be read. Callers should treat None as
    "unknown" and fall back to safer, more conservative behaviour.
    """
    try:
        if not gcode_path or not os.path.isfile(gcode_path):
            return None
        size = os.path.getsize(gcode_path)
        read_from = max(0, size - ACE_REFERENCED_TOOLS_TAIL_BYTES)
        with open(gcode_path, "rb") as f:
            f.seek(read_from)
            tail = f.read().decode("utf-8", errors="replace")
        # Trailer format from mmu_ace_metadata.process_file:
        #   ; referenced_tools = 0,2,3
        for line in reversed(tail.splitlines()):
            stripped = line.strip()
            if stripped.startswith("; referenced_tools"):
                _, _, value = stripped.partition("=")
                tools = []
                for tok in value.strip().split(","):
                    tok = tok.strip()
                    if not tok:
                        continue
                    tools.append(int(tok))
                return sorted(set(tools))
    except Exception as exc:
        logging.warning(f"_read_referenced_tools failed for {gcode_path}: {exc}")
    return None

FILAMENT_POS_UNKNOWN = -1
FILAMENT_POS_UNLOADED = 0 # Parked in gate
FILAMENT_POS_HOMED_GATE = 1 # Homed at either gate or gear sensor (currently assumed mutually exclusive sensors)
FILAMENT_POS_START_BOWDEN = 2 # Point of fast load portion
FILAMENT_POS_IN_BOWDEN = 3 # Some unknown position in the bowden
FILAMENT_POS_END_BOWDEN = 4 # End of fast load portion
FILAMENT_POS_HOMED_ENTRY = 5 # Homed at entry sensor
FILAMENT_POS_HOMED_EXTRUDER = 6 # Collision homing case at extruder gear entry
FILAMENT_POS_EXTRUDER_ENTRY = 7 # Past extruder gear entry
FILAMENT_POS_HOMED_TS = 8 # Homed at toolhead sensor
FILAMENT_POS_IN_EXTRUDER = 9 # In extruder past toolhead sensor
FILAMENT_POS_LOADED = 10 # Homed to nozzle

DIRECTION_LOAD = 1
DIRECTION_UNKNOWN = 0
DIRECTION_UNLOAD = -1

ACTION_IDLE = 'Idle'
ACTION_LOADING = 'Loading'
ACTION_LOADING_EXTRUDER = 'Loading Ext'
ACTION_UNLOADING = 'Unloading'
ACTION_UNLOADING_EXTRUDER = 'Unloading Ext'
ACTION_FORMING_TIP = 'Forming Tip'
ACTION_CUTTING_TIP = 'Cutting Tip'
ACTION_HEATING = 'Heating'
ACTION_CHECKING = 'Checking'
ACTION_HOMING = 'Homing'
ACTION_SELECTING = 'Selecting'
ACTION_CUTTING_FILAMENT = 'Cutting Filament'
ACTION_PURGING = 'Purging'

class MmuAceFilament:
    name: str = "Filament"
    position: int = 0
    pos: int = FILAMENT_POS_UNKNOWN
    direction: int = DIRECTION_UNKNOWN

class MmuAce:
    enabled: bool = True
    units: List[MmuAceUnit] = []
    tools: List[MmuAceTool] = []
    unit: int = UNIT_UNKNOWN
    print_state: MmuAcePrintState = MmuAcePrintState.UNKNOWN
    is_paused: bool = False
    is_homed: bool = True  # ACE selector is virtual - always "homed" to enable manual load/unload buttons
    gate: int = TOOL_GATE_UNKNOWN
    tool: int = TOOL_GATE_UNKNOWN
    loaded_gate: int = TOOL_GATE_UNKNOWN  # Track which gate is physically loaded in extruder
    ttg_map: List[int] = []
    num_toolchanges: int = 0
    last_tool: int = TOOL_GATE_UNKNOWN
    next_tool: int = TOOL_GATE_UNKNOWN
    operation: str = ""
    filament: MmuAceFilament = MmuAceFilament()
    endless_spool_groups: List[int] = []
    action: str = ACTION_IDLE
    # No ACE connected and GoKlipper reports the external spool in use
    # (filament_hub.ext_spool). Reported to the web UIs as the bypass gate;
    # `enabled` keeps meaning "ACE hardware present" for everything else.
    external_spool: bool = False
    # filament_hub.filament_present: the toolhead filament sensor (an encoder
    # on KS1) sees filament. Only meaningful while external_spool is set.
    external_filament_present: bool = False

    def __init__(self):
        self.units = [
            MmuAceUnit(0, "ACE 1")
        ]

        self.tools = []

class PrinterController:
    async def send_request(self, method: str, params: Dict[str, Any], default: Any = Sentinel.MISSING) -> Any:
        pass

    async def query_objects(self,
                            objects: Mapping[str, Optional[List[str]]],
                            default: Union[Sentinel, _T] = Sentinel.MISSING
                            ) -> Union[_T, Dict[str, Any]]:
        pass

    async def subscribe_objects(
            self,
            objects: Mapping[str, Optional[List[str]]],
            callback: Optional[SubCallback] = None,
            default: Union[Sentinel, _T] = Sentinel.MISSING
    ) -> Union[_T, Dict[str, Any]]:
        pass


class KlippyPrinterController(PrinterController):
    def __init__(self, _server):
        self.server = _server
        self.klippy_apis: KlippyAPI = self.server.lookup_component("klippy_apis")
        self.klippy: KlippyConnection = self.server.lookup_component("klippy_connection")

    async def _send_klippy_request(
            self,
            method: str,
            params: Dict[str, Any],
            default: Any = Sentinel.MISSING,
            transport: Optional[APITransport] = None
    ) -> Any:
        logging.debug(f"Sending {method} with params: {json.dumps(params)}")
        try:
            req = WebRequest(method, params, transport=transport or self)
            result = await self.klippy.request(req)
            logging.debug(f"Result of {method}: {json.dumps(result)}")
        except self.server.error:
            logging.warning(f"Error sending {method} with params: {json.dumps(params)}")
            if default is Sentinel.MISSING:
                raise
            result = default
        return result

    async def send_request(self, method: str,
                           params: Dict[str, Any],
                           default: Any = Sentinel.MISSING) -> Any:
        logging.debug(f"Sending {method} with params: {json.dumps(params)}")
        return await self._send_klippy_request(method, params, default)
        # return await self.klippy_apis._send_klippy_request(method, params, default)

    async def send_gcode(self, script: str) -> Any:
        """Send G-code script to GoKlipper"""
        logging.info(f"Sending G-code: {script}")
        return await self.send_request("gcode/script", {"script": script})

    async def query_objects(self,
                            objects: Mapping[str, Optional[List[str]]],
                            default: Union[Sentinel, _T] = Sentinel.MISSING
                            ) -> Union[_T, Dict[str, Any]]:
        return await self.klippy_apis.query_objects(objects, default)

    async def subscribe_objects(
            self,
            objects: Mapping[str, Optional[List[str]]],
            callback: Optional[SubCallback] = None,
            default: Union[Sentinel, _T] = Sentinel.MISSING
    ) -> Union[_T, Dict[str, Any]]:
        return await self.klippy_apis.subscribe_objects(objects, callback, default)

# printer controller for test with remote printer
class RemotePrinterController(PrinterController):
    def __init__(self, server, _host):
        self.host = _host
        self.server = server
        self.http_client: HttpClient = self.server.lookup_component("http_client")

    async def _send_event(self, name: str, args: dict | None = None):
        name = name.strip("/").replace(".", "/")

        response: HttpResponse
        if args is not None:
            logging.debug(f"Sending POST {name} with args: {json.dumps(args)}")
            response = await self.http_client.post(f"{self.host}/printer/{name}", body=args)
        else:
            logging.debug(f"Sending GET {name} with args: {json.dumps(args)}")
            response = await self.http_client.get(f"{self.host}/printer/{name}")

        logging.debug(f"Response: {response.status_code}")

        if response.has_error():
            raise ValueError(f"error {response.status_code}: {response.text}")

        result = response.json()

        if "result" in result:
            result = result["result"]

        logging.debug(f"Result: {json.dumps(result)}")

        return result

    async def query_objects(self,
                            objects: Mapping[str, Optional[List[str]]],
                            default: Union[Sentinel, _T] = Sentinel.MISSING
                            ) -> Union[_T, Dict[str, Any]]:
        raise NotImplementedError("Remote printer does not support queries")

    async def subscribe_objects(
            self,
            objects: Mapping[str, Optional[List[str]]],
            callback: Optional[SubCallback] = None,
            default: Union[Sentinel, _T] = Sentinel.MISSING
    ) -> Union[_T, Dict[str, Any]]:
        raise NotImplementedError("Remote printer does not support subscriptions")

def rgb_to_rgba(rgb: List[int]) -> List[int]:
    return [rgb[0], rgb[1], rgb[2], 255]

def rgba_to_hex(rgba: List[int]) -> str:
    return '{:02X}{:02X}{:02X}{:02X}'.format(*rgba)

def hex_to_rgb(hex: str) -> List[int]:
    return [int(hex[i:i+2], 16) for i in (0, 2, 4)]

def hex_to_rgba(hex: str) -> List[int]:
    """Parse RRGGBB or RRGGBBAA, with or without a leading '#'.

    The two shipped UIs disagree: Fluidd echoes back the 8-digit value from the
    mmu status, while Mainsail forwards Spoolman's 6-digit filament.color_hex.
    Requiring 8 digits made any colour coming from Spoolman raise ValueError out
    of the gcode handler.
    """
    value = (hex or "").strip().lstrip("#")
    if len(value) == 6:
        value += "FF"
    if len(value) != 8:
        raise ValueError(f"expected an RRGGBB or RRGGBBAA colour, got {hex!r}")
    return [int(value[i:i+2], 16) for i in (0, 2, 4, 6)]

def get_material_temperature(material: str) -> int:
    """Get default printing temperature for material type"""
    temps = {
        "PLA": 210,
        "PETG": 240,
        "ABS": 250,
        "ASA": 250,
        "TPU": 230,
        "NYLON": 250,
        "PC": 270,
        "PP": 220,
    }
    return temps.get(material.upper(), 210)

@dataclass
class _ParkedGate:
    """A gate auto-match is leaving alone for now, and why.

    reason is "refused" (Spoolman answered no: missing, archived, wrong
    material, or another gate holds the spool) or "unreachable" (no answer).
    When another gate holding the spool is the reason, blocker and spool_id
    name it, so the gate is let go as soon as that claim ends rather than when
    the timer runs out - see _release_unblocked_gates.
    """
    until: float
    reason: str
    blocker: Optional[int] = None
    spool_id: Optional[int] = None


class MmuAceController:
    ace: MmuAce
    server: Any

    printer: PrinterController


    def __init__(self, server: Server, host: str | None,
                 spool_forget_after: float = MmuAceSpoolStore.DEFAULT_FORGET_AFTER_S,
                 auto_match_mode: str = "off",
                 sku_spool_id="off",
                 vendor_prefixes: Optional[dict] = None):
        self.server = server
        self.eventloop = self.server.get_event_loop()
        self._last_status_update = 0.0
        self._status_update_task: Optional[asyncio.Task] = None
        # Tracks the single in-flight _plan_load_ace retry loop. set_ace() can be
        # re-entered (via reinit()); without tracking, overlapping retry loops
        # would both poll query_objects for up to ~20s.
        self._plan_load_task: Optional[asyncio.Task] = None
        self._status_update_delay = 0.2  # 200ms debounce for rapid commands
        self._throttle_delay = 0.3  # 300ms minimum delay between updates (max 3/sec)
        self._pending_update = False  # Flag to track if update is needed

        # Spoolman IDs the user assigned, by global gate index. This map is the
        # authority: _set_ace_status() rebuilds every gate from raw hub data on
        # each poll, so anything held only on the gate object is transient. Only
        # IDs from here reach Spoolman (#89, #107, #141).
        self._manual_spool_overrides: dict[int, int] = {}
        # ...and the same assignments on disk, so they survive a restart.
        self._spool_store = MmuAceSpoolStore(self.server, forget_after=spool_forget_after)

        # Off unless asked for; see MmuAceSpoolMatcher for how a gate is matched.
        # The SKU format, with the user's vendor codes; shared with the matcher so
        # the gate display and the spool ID read agree on what a SKU is.
        self.sku_format = SkuFormat(vendor_prefixes)
        self._matcher = MmuAceSpoolMatcher(server, auto_match_mode, sku_spool_id,
                                           self.sku_format)
        self._matcher.on_spool = self._note_spoolman_spool
        self._auto_match_inflight: set = set()
        # The spool each gate was last matched against, so a gate is only asked
        # about when what is in it changes. See _maybe_auto_match.
        self._auto_match_seen: dict = {}
        # Gates auto-match is leaving alone until a deadline, by gate. The tag
        # cannot change without the identity changing, but the Spoolman record it
        # was checked against can (material corrected, spool unarchived or
        # created), so a refusal is looked at again after TAG_RECHECK_S; an
        # outage after SPOOLMAN_RETRY_S, not on every rebuild, or it costs a
        # timed-out request and a log line per gate per hub poll.
        self._parked: dict[int, _ParkedGate] = {}
        # Whether the last auto-match attempt reached Spoolman, so an outage is
        # logged when it starts rather than on every retry.
        self._spoolman_reachable = True
        self._spoolman_missing_logged = False
        # The one timer that wakes for the earliest _parked deadline, and that
        # deadline; see _recheck_parked. _sleep is asyncio.sleep, held here so
        # tests can stand in for the wait.
        self._recheck_task = None
        self._recheck_at: Optional[float] = None
        self._sleep = asyncio.sleep

        # What Spoolman says about each spool a gate is bound to, by spool ID:
        # vendor and filament name, which fill in what the SKU parse could not name
        # (see _apply_spoolman_info). _spool_info_failed_at rate-limits a lookup
        # that failed or found nothing, so a gate cannot cost a request per poll.
        self._spool_info: dict = {}
        self._spool_info_inflight: set = set()
        self._spool_info_failed_at: dict = {}

        # Strong references to fire-and-forget tasks: asyncio keeps only a weak
        # one, so a task nobody holds can be collected part-way through. That bit
        # on real hardware - see _spawn.
        self._background_tasks: set = set()

        # LRU Cache for filament temperature info (key: "unit_id-gate_index-sku")
        # Limit to 16 entries (2x max gates) to prevent memory leak
        self._filament_temp_cache: OrderedDict = OrderedDict()
        self._max_cache_size = 16  # 2x max gates (8 gates * 2)

        # Cache for gate lookups (key: gate_index, value: (unit, gate))
        # Also LRU with same size limit to prevent unbounded growth
        self._gate_lookup_cache: OrderedDict = OrderedDict()
        self._max_gate_cache_size = 16  # Match temp cache size

        if host is None:
            self.printer = KlippyPrinterController(self.server)
        else:
            self.printer = RemotePrinterController(self.server, host)

        self._last_gate_fingerprint: str = ""
        # Last temperature message logged per (unit_id, gate_index), used to
        # log gate temperatures only when they change (issue #130).
        self._last_gate_temp_log: Dict[tuple, Optional[str]] = {}

        # Optional callback invoked at the end of _disable_ace(). Wired
        # by MmuAcePatcher to also clear its subscription diff cache,
        # since that cache lives on the patcher, not the controller.
        self._on_ace_disabled: Optional[Callable[[], None]] = None

        # Last filament_hub.ext_spool seen. Subscription updates only carry the
        # keys that changed, so this outlives the update that set it.
        self._hub_ext_spool: bool = False

        # What the bypass shows while the external spool is in use (Happy Hare
        # 4.2's bypass_filament). The Spoolman active spool wins; without one,
        # the printer's own external spool setting. See bypass_filament.
        self._bypass_spool_id: Optional[int] = None
        self._bypass_spool_info: BypassFilament = NO_BYPASS_FILAMENT
        self._ext_filament: BypassFilament = NO_BYPASS_FILAMENT
        self._ext_filament_mtime: Optional[float] = None
        # The bypass spool being fetched, and when its last fetch failed.
        self._bypass_spool_fetching: Optional[int] = None
        self._bypass_spool_failed_at: Optional[float] = None
        # Sends a Spoolman pick for the bypass on to the printer's own external
        # spool setting (gkapi). None = off. Set by MmuAcePatcher.
        self.gkapi: Optional[GkapiRpcClient] = None
        # The spool picked in Spoolman whose details are still on their way;
        # only a pick is sent on, so a value set on the screen since is kept.
        self._ext_spool_sync_pending: Optional[int] = None
        # The next setting to send, and whether a sender task is running.
        self._ext_spool_outbox: Optional[ExtSpoolInfo] = None
        self._ext_spool_sending: bool = False

        # Start periodic cache cleanup task (runs every 60 seconds)
        # Removes expired temperature cache entries to prevent slow memory leak
        asyncio.create_task(self._periodic_cache_cleanup())

        # Reading the store is async and __init__ is not, so it runs as a task.
        # Assignments land a moment after startup and are picked up by the first
        # status rebuild that sees a matching gate.
        self._spawn(self._load_spool_assignments())

    async def _load_spool_assignments(self):
        await self._spool_store.load()

    @staticmethod
    def _is_no_ace_error(error: Exception) -> bool:
        message = str(error).lower()
        return (
            "filament hub not exist" in message
            or ("filament_hub" in message and "not exist" in message)
            or "11503" in message
        )

    @staticmethod
    def _has_filament_hub_data(result: Any) -> bool:
        if not isinstance(result, dict):
            return False

        filament_hub = result.get("filament_hub")
        if not isinstance(filament_hub, dict):
            return False

        return isinstance(filament_hub.get("filament_hubs"), list)

    def _disable_ace(self, reason: str):
        if self.ace.enabled:
            logging.warning(f"ACE disabled: {reason}")
        else:
            logging.info(f"ACE remains disabled: {reason}")

        self.ace.enabled = False
        self.ace.units = [MmuAceUnit(0, "ACE 1")]
        self.ace.tools = []
        self.ace.ttg_map = []
        self._invalidate_gate_cache()
        self._last_gate_fingerprint = ""  # force status push on next _set_ace_status
        self._handle_status_update(force=True)

        if self._on_ace_disabled is not None:
            self._on_ace_disabled()

    def _update_external_spool(self, filament_hub: Any) -> bool:
        """Track GoKlipper's external-spool fields from a filament_hub status.

        Decoded from gklib (KS1 2.7.3.5, FilamentHub.Get_status):
        ext_spool = no ACE connected and the current print is not an ACE print;
        filament_present = toolhead filament sensor. Checked on a KS1 with the
        ACE off: hand-loading filament sets filament_present 1, pulling it out 0.

        Returns True when what get_status() reports changed, so the caller
        pushes an update.
        """
        if not isinstance(filament_hub, dict):
            return False

        if "ext_spool" in filament_hub:
            self._hub_ext_spool = bool(filament_hub["ext_spool"])
        present = self.ace.external_filament_present
        if "filament_present" in filament_hub:
            present = bool(filament_hub["filament_present"])

        active = self._hub_ext_spool and not self.ace.enabled
        mode_changed = active != self.ace.external_spool
        present_changed = present != self.ace.external_filament_present

        self.ace.external_spool = active
        self.ace.external_filament_present = present

        if mode_changed:
            logging.info(f"[mmu_ace] External spool mode {'on' if active else 'off'}")
            # Same reason as in _disable_ace: the next push must be a full
            # snapshot, not a diff against the other mode.
            if self._on_ace_disabled is not None:
                self._on_ace_disabled()
        if active:
            # Refetched each time the mode turns on, so a rename or recolour in
            # Spoolman shows up; otherwise only retried after a failed fetch.
            self._refresh_bypass_spool(refetch=mode_changed)

        # A stat per hub update: the screen setting can change at any time and
        # nothing announces it.
        ext_changed = active and self._read_ext_filament()

        return mode_changed or (active and (present_changed or ext_changed))

    def _read_ext_filament(self) -> bool:
        """Re-read EXT_FILAMENT_PATH if it changed. True when what it says changed."""
        try:
            mtime = os.stat(EXT_FILAMENT_PATH).st_mtime
        except OSError:
            mtime = None
        if mtime == self._ext_filament_mtime:
            return False
        self._ext_filament_mtime = mtime

        info = NO_BYPASS_FILAMENT
        if mtime is not None:
            try:
                with open(EXT_FILAMENT_PATH, "r") as f:
                    info = BypassFilament.from_ext_filament(json.load(f))
            except (OSError, ValueError) as e:
                logging.debug(f"[mmu_ace] {EXT_FILAMENT_PATH} not readable: {e}")

        changed = info != self._ext_filament
        self._ext_filament = info
        return changed

    def _spool_in_ace(self, spool_id: int) -> bool:
        """True when an ACE gate is assigned this spool, live or remembered.

        Loading a gate makes its spool Spoolman's active spool, so with the ACE
        off the active spool is often just the last ACE roll. The remembered
        assignments survive a restart, which an in-memory note would not. A
        roll moved from the ACE to the external holder needs its gate
        assignment cleared before it can show as the bypass.
        """
        if spool_id in self._manual_spool_overrides.values():
            return True
        return any(entry.get("spool_id") == spool_id
                   for entry in self._spool_store.entries.values())

    def _refresh_bypass_spool(self, refetch: bool = False):
        """Follow Spoolman's active spool for the bypass, fetching its details."""
        spoolman = self.server.lookup_component("spoolman", None)
        spool_id = getattr(spoolman, "spool_id", None) if spoolman is not None else None
        if not isinstance(spool_id, int) or spool_id <= 0 or self._spool_in_ace(spool_id):
            spool_id = None

        if spool_id != self._bypass_spool_id:
            self._bypass_spool_id = spool_id
            self._bypass_spool_info = NO_BYPASS_FILAMENT
            self._bypass_spool_failed_at = None
            refetch = True
        if spool_id is None or self._bypass_spool_fetching == spool_id:
            return
        if not refetch:
            if self._bypass_spool_info.known:
                return
            failed_at = self._bypass_spool_failed_at
            if failed_at is not None and time.monotonic() - failed_at < self.SPOOL_INFO_RETRY_S:
                return
        self._bypass_spool_fetching = spool_id
        self._spawn(self._fetch_bypass_spool(spool_id))

    def on_active_spool_set(self, spool_id: Optional[int]):
        """spoolman:active_spool_set: a new pick for the bypass, if the mode is on.

        Spoolman's own spool_id is read again in _refresh_bypass_spool, so the
        argument only says that something changed.
        """
        if not self.ace.external_spool:
            return
        before = self.bypass_filament
        self._refresh_bypass_spool()
        self._ext_spool_sync_pending = self._bypass_spool_id
        if self._bypass_spool_id is not None and self._bypass_spool_info.known:
            self._sync_ext_spool(self._bypass_spool_info)
        if self.bypass_filament != before:
            self._handle_status_update(force=True)

    def _sync_ext_spool(self, bypass: BypassFilament):
        """Send a picked bypass spool to the printer's external spool setting."""
        if self._ext_spool_sync_pending != bypass.spool_id:
            return
        self._ext_spool_sync_pending = None
        if self.gkapi is None:
            return
        material = ExtSpoolMaterial.parse(bypass.material)
        if material is None or len(bypass.color) < 6:
            logging.info(f"[mmu_ace] Spool {bypass.spool_id}: material {bypass.material!r} "
                         "or its colour has no match on the printer screen; "
                         "external spool setting left as it is")
            return
        info = ExtSpoolInfo(material=material, rgb=tuple(hex_to_rgb(bypass.color[:6])))
        # The screen may have changed it since the last hub update re-read it.
        self._read_ext_filament()
        current = self._ext_filament
        if current.material == material.value and current.color[:6] == info.hex:
            return
        self._ext_spool_outbox = info
        if not self._ext_spool_sending:
            self._ext_spool_sending = True
            self._spawn(self._send_ext_spool())

    async def _send_ext_spool(self):
        """Background task (see _spawn): nothing waits on it, a failure is only logged.

        One sender at a time, always sending the latest pick, so two quick
        picks cannot reach gkapi in the wrong order.
        """
        try:
            while self._ext_spool_outbox is not None:
                info, self._ext_spool_outbox = self._ext_spool_outbox, None
                gkapi = self.gkapi
                if gkapi is None:
                    return
                try:
                    await gkapi.set_ext_spool(info)
                    logging.info(f"[mmu_ace] Printer external spool set to {info.material.value} "
                                 f"#{info.hex} (screen shows it after a restart)")
                except Exception as e:
                    logging.error(f"[mmu_ace] Could not set the printer's external spool: {e}")
        finally:
            self._ext_spool_sending = False

    async def _fetch_bypass_spool(self, spool_id: int):
        try:
            spool = await self._matcher.get_spool(spool_id)
        except Exception as e:
            # Shown from the printer's own setting until Spoolman answers.
            logging.info(f"[mmu_ace] Bypass spool {spool_id}: details unavailable ({e})")
            if spool_id == self._bypass_spool_id:
                self._bypass_spool_failed_at = time.monotonic()
            return
        finally:
            if self._bypass_spool_fetching == spool_id:
                self._bypass_spool_fetching = None
        if spool_id != self._bypass_spool_id:
            return  # Picked something else meanwhile.
        if spool is None:
            logging.info(f"[mmu_ace] Bypass spool {spool_id} not found in Spoolman")
            self._bypass_spool_failed_at = time.monotonic()
            return
        info = self._bypass_info_from_spool(spool)
        if info != self._bypass_spool_info:
            self._bypass_spool_info = info
            if self.ace.external_spool:
                self._handle_status_update(force=True)
        self._sync_ext_spool(info)

    @classmethod
    def _bypass_info_from_spool(cls, spool: dict) -> BypassFilament:
        """A Spoolman spool (its raw JSON) as the bypass filament."""
        filament = spool.get("filament") or {}
        naming = cls._read_spoolman_info(spool)
        vendor: str = naming["vendor"] or ""
        name: str = naming["name"] or ""
        material = str(filament.get("material") or "").strip()
        hexes = str(filament.get("color_hex") or filament.get("multi_color_hexes") or "")
        hex6 = hexes.split(",")[0].strip().lstrip("#").upper()[:6]
        if len(hex6) != 6 or any(c not in string.hexdigits for c in hex6):
            hex6 = ""
        spool_id = spool.get("id")
        temperature = filament.get("settings_extruder_temp")
        return BypassFilament(
            filament_name=cls._spoolman_filament_name(vendor, name) or material,
            material=material,
            vendor=vendor,
            color=f"{hex6}FF" if len(hex6) == 6 else "",
            spool_id=spool_id if isinstance(spool_id, int) else -1,
            temperature=temperature if isinstance(temperature, int) else -1,
        )

    @property
    def bypass_filament(self) -> BypassFilament:
        """What the bypass holds: the Spoolman pick, else the printer's setting."""
        if self._bypass_spool_id is not None and self._bypass_spool_info.known:
            return self._bypass_spool_info
        return self._ext_filament

    def _handle_status_update(self, force: bool = False, throttle: bool = False):
        """Send status update notification with debouncing or throttling.

        Args:
            force: If True, send full update immediately (bypass all delays).
            throttle: If True, throttle updates (max 1 per 300ms).
                     Multiple rapid calls result in only ONE update with latest state.
            If False, debounce updates (only last update sent after 200ms).
        """
        if force:
            # Cancel any pending update
            if self._status_update_task is not None and not self._status_update_task.done():
                self._status_update_task.cancel()
            self._pending_update = False

            # Send immediately
            self._send_status_update()
        elif throttle:
            # Mark that an update is needed
            self._pending_update = True

            # If no task is running, start throttle timer
            if self._status_update_task is None or self._status_update_task.done():
                self._status_update_task = self.eventloop.create_task(
                    self._throttled_status_update()
                )
            # If task is already running, it will pick up the pending flag
        else:
            # Debounce: cancel previous task and schedule new one
            if self._status_update_task is not None and not self._status_update_task.done():
                self._status_update_task.cancel()

            self._status_update_task = self.eventloop.create_task(
                self._debounced_status_update()
            )

    async def _throttled_status_update(self):
        """Throttled status update - sends at most every 300ms with cleanup"""
        max_iterations = 100  # Prevent infinite loops
        iterations = 0

        try:
            while self._pending_update and iterations < max_iterations:
                # Clear the pending flag
                self._pending_update = False

                # Send the current state
                self._send_status_update()

                # Wait minimum delay
                await asyncio.sleep(self._throttle_delay)
                iterations += 1

            if iterations >= max_iterations:
                logging.warning(f"Status update throttle reached max iterations ({max_iterations})")
        except asyncio.CancelledError:
            pass  # Task was cancelled, that's fine
        finally:
            # Cleanup: Set task reference to None to allow garbage collection
            self._status_update_task = None

    async def _debounced_status_update(self):
        """Debounced status update - waits before sending with cleanup"""
        try:
            await asyncio.sleep(self._status_update_delay)
            self._send_status_update()
        except asyncio.CancelledError:
            pass  # Task was cancelled, that's fine
        finally:
            # Cleanup: Set task reference to None to allow garbage collection
            self._status_update_task = None

    def _send_status_update(self):
        """Send full status update"""
        try:
            status = self.get_status()
            self.server.send_event("mmu_ace:status_update", asdict(status))
            self._last_status_update = time.time()
        except Exception as e:
            logging.error(f"Error sending status update: {e}")

    def _get_gate_by_index(self, gate_index: int) -> Optional[Tuple[MmuAceUnit, MmuAceGate]]:
        """Get gate by global index with caching for performance.

        Args:
            gate_index: Global gate index (0-7 for 2 units with 4 gates each)

        Returns:
            Tuple of (unit, gate) or None if not found
        """
        # Check cache first
        if gate_index in self._gate_lookup_cache:
            # Move to end (most recently used)
            self._gate_lookup_cache.move_to_end(gate_index)
            return self._gate_lookup_cache[gate_index]

        # Linear search through units
        current_gate_index = gate_index
        for unit in self.ace.units:
            if current_gate_index < len(unit.gates):
                result = (unit, unit.gates[current_gate_index])

                # Cache the result with LRU eviction
                if len(self._gate_lookup_cache) >= self._max_gate_cache_size:
                    # Remove oldest entry (FIFO/LRU)
                    self._gate_lookup_cache.popitem(last=False)

                self._gate_lookup_cache[gate_index] = result
                return result
            current_gate_index -= len(unit.gates)

        return None

    def _invalidate_gate_cache(self):
        """Invalidate gate lookup cache when units change."""
        self._gate_lookup_cache.clear()

    def _cleanup_expired_cache_entries(self):
        """Remove expired entries from temperature cache.

        Reduces cache timeout from 60s to 30s for RAM-constrained systems.
        Prevents accumulation of stale entries over time.
        """
        current_time = time.time()
        expired_keys = [
            key for key, (_, timestamp) in self._filament_temp_cache.items()
            if current_time - timestamp > 30  # 30s for RAM-constrained systems (was 60s)
        ]
        for key in expired_keys:
            del self._filament_temp_cache[key]

        if expired_keys:
            logging.debug(f"Cache cleanup: Removed {len(expired_keys)} expired temperature entries")

    async def _periodic_cache_cleanup(self):
        """Periodically clean up expired cache entries.

        Runs every 60 seconds to remove stale entries from temperature cache.
        Prevents slow memory leak from expired but retained cache entries.
        """
        while True:
            await asyncio.sleep(60)  # Run every 60 seconds
            try:
                self._cleanup_expired_cache_entries()
            except Exception as e:
                logging.error(f"Cache cleanup failed: {e}")

    def _send_fast_update(self):
        """Send full status update immediately (no throttling for fast path)"""
        try:
            # Send complete status for Fluidd compatibility, but immediately
            status = self.get_status()
            self.server.send_event("mmu_ace:status_update", asdict(status))
            self._last_fast_update = time.time()
            logging.info(f"Fast update sent: gate={self.ace.gate}, tool={self.ace.tool}")
        except Exception as e:
            logging.error(f"Error sending fast update: {e}")

    async def _fast_update_cooldown_handler(self):
        """Wait for cooldown period, then send full status update"""
        try:
            await asyncio.sleep(self._fast_update_cooldown)
            # After cooldown, send full update
            self._send_status_update()
            logging.info("Fast path cooldown complete, full status sent")
        except asyncio.CancelledError:
            # Another fast update came in, this is fine
            pass

    def set_ace(self, ace: MmuAce):
        self.ace = ace
        self._handle_status_update(force=True)

        # Cancel a retry loop left over from an earlier set_ace()/reinit() call
        # so only one _plan_load_ace can poll at a time.
        if self._plan_load_task is not None and not self._plan_load_task.done():
            logging.info("set_ace: cancelling stale _plan_load_ace task")
            self._plan_load_task.cancel()
        self._plan_load_task = self.eventloop.create_task(self._plan_load_ace())

    async def _plan_load_ace(self, retry=10, delay=2):
        for _ in range(retry):
            success = False
            try:
                # Check if filament_hub is in the object list before querying it.
                # This prevents a fatal crash in Anycubic gklib on some firmware versions (e.g. KS1M 2.6.9.3 without ACE)
                # where querying a non-existent filament_hub causes a nil pointer panic.
                try:
                    list_result = await self.server.lookup_component("klippy").request(WebRequest("objects/list"))
                    if list_result and "objects" in list_result and "filament_hub" not in list_result["objects"]:
                        logging.info("filament_hub not in objects/list, skipping ACE initialization.")
                        self._disable_ace("filament_hub object unavailable on this printer")
                        return
                    # also fallback to list_endpoints
                    endpoints = await self.printer.send_request("list_endpoints", {})
                    if endpoints and isinstance(endpoints, list) and not any("filament_hub" in str(e) for e in endpoints):
                        logging.info("filament_hub not in list_endpoints, skipping ACE initialization.")
                        self._disable_ace("filament_hub endpoints unavailable on this printer")
                        return
                except Exception as eval_e:
                    logging.debug(f"Pre-check for filament_hub failed: {eval_e}")

                # await self._load_mmu_ace_config()
                klippy_apis: KlippyAPI = self.server.lookup_component("klippy_apis")
                result = await klippy_apis.query_objects({ "filament_hub": None })
                if not self._has_filament_hub_data(result):
                    self._disable_ace("ACE not connected at startup — will re-enable on reconnect")
                    # The same answer says whether the external spool is in use;
                    # later updates only carry changes, so read it now.
                    if isinstance(result, dict) and self._update_external_spool(result.get("filament_hub")):
                        self._handle_status_update(force=True)
                    try:
                        await self.printer.subscribe_objects(
                            {"filament_hub": None},
                            self._handle_mmu_ace_status_update
                        )
                        logging.info("[mmu_ace] Subscribed to filament_hub for reconnect detection")
                    except Exception as sub_e:
                        logging.warning(f"[mmu_ace] Could not subscribe for reconnect detection: {sub_e}")
                    return
                success = True
            except Exception as e:
                if self._is_no_ace_error(e):
                    self._disable_ace(str(e))
                    return
                logging.error(f"Error contacting moonraker: {e}")
                success = False
            if success:
                logging.info("Contacted moonraker")
                break
            logging.warning(f"Moonraker not available. {f'Retrying in {delay} seconds...' if retry > 1 else ''}")
            await asyncio.sleep(delay)

        if not success:
            logging.warning("Skipping ACE initialization because filament_hub is unavailable")
            return

        try:
            await self._load_ace()
        except Exception as e:
            logging.error(f"Error loading mmu ace: {e}")

    async def _load_ace(self):
        await self._load_mmu_ace_config()
        if not self.ace.enabled:
            return

        await self._subscribe_mmu_ace_status_update()
        if not self.ace.enabled:
            return

        self._handle_status_update(force=True)

    async def _load_mmu_ace_config(self):
        try:
            result = await self.printer.query_objects({ "filament_hub": None })
        except Exception as e:
            if self._is_no_ace_error(e):
                self._disable_ace(str(e))
                return
            raise

        if not self._has_filament_hub_data(result):
            self._disable_ace("filament_hub config not present in query response")
            return

        logging.debug(f"mmu ace config: {result}")

    async def _subscribe_mmu_ace_status_update(self):
        if not self.ace.enabled:
            return

        try:
            result = await self.printer.subscribe_objects(
                {"filament_hub": None},
                self._handle_mmu_ace_status_update
            )
        except Exception as e:
            if self._is_no_ace_error(e):
                self._disable_ace(str(e))
                return
            raise

        if not self._has_filament_hub_data(result):
            self._disable_ace("filament_hub missing from subscription response")
            if isinstance(result, dict) and self._update_external_spool(result.get("filament_hub")):
                self._handle_status_update(force=True)
            return

        logging.debug(f"mmu ace status subscribe: {result}")

        filament_hub = result["filament_hub"]

        # Fetch temperature info for all gates with material (initial load)
        # Collect all temperature fetch tasks for parallel execution
        temp_tasks = []
        task_metadata = []  # Store (hub, slot) references to apply results later

        for hub in filament_hub["filament_hubs"]:
            hub_id = hub["id"]
            for slot in hub["slots"]:
                gate_index = slot["index"]
                sku = slot.get("sku", "")
                source = slot.get("source", 3)

                # Only query for gates with material (source=1 RFID or source=2 user-edited)
                # Skip empty gates (source=3)
                if source in [1, 2]:
                    task = self._get_filament_temperature_info(hub_id, gate_index, sku)
                    temp_tasks.append(task)
                    task_metadata.append((hub, slot))

        # Execute all temperature fetches in parallel (8x faster startup)
        if temp_tasks:
            logging.info(f"Fetching temperature data for {len(temp_tasks)} gates in parallel...")
            results = await asyncio.gather(*temp_tasks, return_exceptions=True)

            # Apply results back to slots
            for i, temp_data in enumerate(results):
                hub, slot = task_metadata[i]
                if isinstance(temp_data, Exception):
                    logging.warning(f"Failed to fetch temperature for gate {slot['index']}: {temp_data}")
                elif temp_data:
                    slot["temperature"] = temp_data

        self._set_ace_status(filament_hub)

    async def _handle_mmu_ace_status_update(self, status: Dict[str, Any], _: float):
        if "filament_hub" in status:
            filament_hub = status["filament_hub"]
            logging.debug(f"mmu ace status update: {filament_hub}")

            if not isinstance(filament_hub, dict):
                logging.warning(f"Ignoring malformed filament_hub update: {filament_hub}")
                return

            if "filament_hubs" not in filament_hub:
                # Partial update: filament_hubs unchanged. current_filament or the
                # external-spool fields (ext_spool, filament_present) may have changed.
                external_changed = self._update_external_spool(filament_hub)
                current_filament = filament_hub.get("current_filament")

                if current_filament is not None:
                    self._sync_loaded_gate_from_current_filament(current_filament)
                    self._handle_status_update(force=True)
                elif external_changed:
                    self._handle_status_update(force=True)
                else:
                    logging.debug(
                        "Ignoring partial filament_hub update without current_filament: "
                        f"{list(filament_hub.keys())}"
                    )
                return

            filament_hubs = filament_hub["filament_hubs"]

            if not isinstance(filament_hubs, list):
                # filament_hubs=null: ACE cable disconnected at runtime.
                # GoKlipper sends filament_hubs=[...] on reconnect.
                # subscription callback handles re-enable automatically.
                if self.ace.enabled:
                    self._disable_ace("ACE cable disconnected (filament_hubs=null)")
                if self._update_external_spool(filament_hub):
                    self._handle_status_update(force=True)
                return

            # Fetch temperature info for all gates with material
            # Collect all temperature fetch tasks for parallel execution
            temp_tasks = []
            task_metadata = []  # Store (hub, slot) references to apply results later

            for hub in filament_hub["filament_hubs"]:
                hub_id = hub["id"]
                for slot in hub["slots"]:
                    gate_index = slot["index"]
                    sku = slot.get("sku", "")
                    source = slot.get("source", 3)

                    # Only query for gates with material (source=1 RFID or source=2 user-edited)
                    # Skip empty gates (source=3)
                    if source in [1, 2]:
                        task = self._get_filament_temperature_info(hub_id, gate_index, sku)
                        temp_tasks.append(task)
                        task_metadata.append((hub, slot))

            # Execute all temperature fetches in parallel
            if temp_tasks:
                results = await asyncio.gather(*temp_tasks, return_exceptions=True)

                # Apply results back to slots
                for i, temp_data in enumerate(results):
                    hub, slot = task_metadata[i]
                    if isinstance(temp_data, Exception):
                        logging.warning(f"Failed to fetch temperature for gate {slot['index']}: {temp_data}")
                    elif temp_data:
                        slot["temperature"] = temp_data

            self._set_ace_status(filament_hub)

    async def _get_filament_temperature_info(self, unit_id: int, gate_index: int, sku: str) -> Optional[Dict[str, Any]]:
        """Get filament temperature info from ACE hardware with time-based caching.

        Cache expires after 60 seconds to allow detection of RFID tag changes.

        Args:
            unit_id: ACE unit ID (0 or 1)
            gate_index: Local gate index (0-3)
            sku: SKU code for cache key

        Returns:
            Dict with 'min' and 'max' temperature, or None if not available
        """
        # Create cache key from unit, gate, and SKU
        cache_key = f"{unit_id}-{gate_index}-{sku}"

        # Check if cached data is still valid (< 60 seconds old)
        if cache_key in self._filament_temp_cache:
            cached_data, timestamp = self._filament_temp_cache[cache_key]
            age = time.time() - timestamp
            if age < 60:  # Cache valid for 60 seconds
                logging.debug(f"Using cached temperature for unit {unit_id} gate {gate_index} (age: {age:.1f}s)")
                return cached_data
            else:
                logging.debug(f"Cache expired for unit {unit_id} gate {gate_index} (age: {age:.1f}s), refreshing...")

        # Query ACE hardware for filament info
        try:
            result = await self.printer.send_request(
                "filament_hub/filament_info",
                {"id": unit_id, "index": gate_index}
            )

            # Extract temperature data
            if result and "extruder_temp" in result:
                temp_data = result["extruder_temp"]
                if isinstance(temp_data, dict) and "min" in temp_data and "max" in temp_data:
                    # Cache the result with timestamp
                    self._filament_temp_cache[cache_key] = (temp_data, time.time())

                    # LRU eviction: remove oldest entry if cache is full
                    if len(self._filament_temp_cache) > self._max_cache_size:
                        oldest_key = next(iter(self._filament_temp_cache))
                        self._filament_temp_cache.pop(oldest_key)
                        logging.debug(f"Evicted oldest cache entry: {oldest_key}")

                    logging.debug(f"Cached temperature for unit {unit_id} gate {gate_index} (SKU: {sku}): {temp_data}")
                    return temp_data

            logging.warning(f"No temperature data in filament_info for unit {unit_id} gate {gate_index}")
            return None

        except Exception as e:
            logging.warning(f"Failed to get filament_info for unit {unit_id} gate {gate_index}: {e}")
            return None

    def _sync_loaded_gate_from_current_filament(self, current_filament: Optional[str]):
        """Synchronize loaded gate state from ACE Hub current_filament value."""
        previous_loaded_gate = self.ace.loaded_gate
        was_loaded = self.ace.filament.pos == FILAMENT_POS_LOADED

        if current_filament is None:
            return

        if current_filament == "":
            if self.ace.loaded_gate != TOOL_GATE_UNKNOWN or was_loaded:
                logging.info("_sync_loaded_gate_from_current_filament: ACE Hub reports no loaded filament, clearing loaded state")

            if previous_loaded_gate != TOOL_GATE_UNKNOWN:
                # Guarded on the transition so this does not fire on every poll while
                # idle. Nothing is loaded, so nothing should be debited - same
                # reasoning as an unmapped gate in _activate_spoolman_for_gate.
                self._spawn(self._activate_spoolman_for_gate(TOOL_GATE_UNKNOWN))

            self.ace.loaded_gate = TOOL_GATE_UNKNOWN
            self.ace.filament.pos = FILAMENT_POS_UNLOADED

            if self.ace.gate in [TOOL_GATE_UNKNOWN, previous_loaded_gate] or was_loaded:
                self.ace.gate = TOOL_GATE_UNKNOWN
                self.ace.tool = TOOL_GATE_UNKNOWN
            return

        try:
            parts = current_filament.split("-")
            if len(parts) != 2:
                raise ValueError(f"unexpected current_filament format: {current_filament}")

            unit_id = int(parts[0])
            local_gate = int(parts[1])
            global_gate = (unit_id * 4) + local_gate
        except Exception as e:
            logging.error(f"_sync_loaded_gate_from_current_filament: Failed to parse current_filament '{current_filament}': {e}")
            return

        self.ace.loaded_gate = global_gate

        if self.ace.filament.pos != FILAMENT_POS_LOADED or self.ace.gate in [TOOL_GATE_UNKNOWN, previous_loaded_gate]:
            logging.info(f"_sync_loaded_gate_from_current_filament: ACE Hub current_filament='{current_filament}', setting MMU gate={global_gate}")
            self.ace.gate = global_gate
            self.ace.tool = global_gate  # Tool = Gate for ACE

        self.ace.filament.pos = FILAMENT_POS_LOADED

        # The only hook that covers a real print. Print start (auto-feed) and
        # firmware-driven tool changes go straight to the ACE and never reach
        # _on_gcode_mmu_load, so hooking MMU_LOAD alone leaves Spoolman pointed at
        # the previous spool for the whole print (see the discussion in #89).
        if global_gate != previous_loaded_gate:
            self._spawn(self._activate_spoolman_for_gate(global_gate))

    async def _activate_spoolman_for_gate(self, gate_index: int):
        """Point Moonraker's [spoolman] active spool at a gate's assigned spool.

        Reads _manual_spool_overrides rather than gate.spool_id, so only an ID the
        user actually asserted can ever reach Spoolman.

        A gate with no assignment deactivates Spoolman's active spool instead of
        leaving the previous one in place. Leaving it would keep debiting the spool
        from the *previous* gate for filament it did not supply, and nothing in
        Spoolman would later show those numbers to be wrong. Losing tracking for an
        unmapped gate is recoverable; silently corrupting another spool's usage is
        not. Moonraker supports a null active spool - it deactivates that way itself
        when the active spool 404s.

        Best-effort by design. This runs off the ACE status rebuild, so a Spoolman
        outage must never propagate into the MMU component.
        """
        try:
            spoolman = self.server.lookup_component("spoolman", None)
            if spoolman is None:
                return

            spool_id = self._manual_spool_overrides.get(gate_index)
            if not spool_id or spool_id <= 0:
                spool_id = None

            # Synchronous at the pinned Moonraker commit, but cheap to tolerate both.
            result = spoolman.set_active_spool(spool_id)
            if inspect.isawaitable(result):
                await result

            if spool_id is None:
                logging.info(f"Gate {gate_index} loaded: no Spoolman spool assigned, "
                             "active spool deactivated")
            else:
                logging.info(f"Gate {gate_index} loaded: active Spoolman spool set to {spool_id}")
        except Exception as e:
            logging.error(f"Error setting active Spoolman spool for gate {gate_index}: {e}")

    def _set_ace_status(self, filament_hub):
        # set units
        ace = self.ace
        ace.units = []
        ace.tools = []

        # Preserve any existing tool-to-gate map across status polls. This
        # method runs on every ACE Hub status update (roughly every 20s), and
        # unconditionally rebuilding ttg_map to the 1:1 default below silently
        # discarded a user's custom mapping a few seconds after they set it
        # (issue #49). We snapshot the current map here and, once the new
        # topology is known, restore it if it still fits; otherwise we keep
        # the freshly built default.
        previous_ttg_map = list(ace.ttg_map)
        ace.ttg_map = []

        # Invalidate gate lookup cache when units change
        self._invalidate_gate_cache()

        # Track global gate index across all units for tool mapping
        global_gate_index = 0

        for hub in filament_hub["filament_hubs"]:
            hub_id = hub["id"]
            unit = MmuAceUnit(hub_id, f"ACE {hub_id + 1}")

            unit.status = hub["status"] if "status" in hub else None
            unit.temp = hub["temp"] if "temp" in hub else None
            unit.humidity = hub["humidity"] if "humidity" in hub else None

            if "dryer_status" in hub:
                unit.dryer = hub["dryer_status"]

            unit.gates = []
            for i, slot in enumerate(hub["slots"]):
                index: int = slot["index"] if "index" in slot else None
                # preload ready shifting runout empty
                status: str = slot["status"] if "status" in slot else None
                sku: str = slot["sku"] if "sku" in slot else ""
                type: str = slot["type"] if "type" in slot else None
                color: list[int] = slot["color"] if "color" in slot else None
                rfid: int = slot["rfid"] if "rfid" in slot else None
                source: int = slot["source"] if "source" in slot else None
                temp_data: dict = slot["temperature"] if "temperature" in slot else None

                gate = MmuAceGate()
                gate.index = index
                gate.material = type
                gate.filament_name = type
                gate.color = rgb_to_rgba(color) if color and len(color) >= 3 else [0, 0, 0, 255]
                gate.rfid = rfid
                gate.source = source
                gate.status = GATE_AVAILABLE if status == "ready" else GATE_EMPTY if status == "empty" or status == "runout" else GATE_UNKNOWN

                # Set temperature from RFID tag if available, otherwise use material default
                temp_msg = None
                if temp_data and isinstance(temp_data, dict) and "min" in temp_data:
                    # Store both min and max from RFID tag
                    gate.temperature_min = temp_data.get("min", -1)
                    gate.temperature_max = temp_data.get("max", -1)
                    # Use min temperature as default (more conservative)
                    gate.temperature = gate.temperature_min
                    temp_msg = f"Gate {index}: Using RFID temperatures min={gate.temperature_min}°C, max={gate.temperature_max}°C"
                elif type:
                    # Fallback to material-based default (no min/max range for defaults)
                    gate.temperature = get_material_temperature(type)
                    gate.temperature_min = -1
                    gate.temperature_max = -1
                    temp_msg = f"Gate {index}: Using material default temperature {gate.temperature}°C for {type}"

                # This method runs on every ACE status update, so only log the
                # resolved temperature when it actually changes for this gate;
                # repeating it every poll was ~64% of the Moonraker log (issue #130).
                if self._last_gate_temp_log.get((hub_id, index)) != temp_msg:
                    self._last_gate_temp_log[(hub_id, index)] = temp_msg
                    if temp_msg:
                        logging.info(temp_msg)

                # Restore or drop this gate's remembered Spoolman assignment before
                # the spool_id branches below read _manual_spool_overrides.
                self._sync_spool_store(global_gate_index, gate, sku)

                # Parse SKU for additional information
                gate.sku = sku
                if sku:
                    sku_info = self.sku_format.parse(sku)
                    gate.vendor = sku_info["vendor"]
                    gate.series = sku_info["series"]
                    gate.color_name = sku_info["color_name"]
                    # Only an ID the user actually assigned. This used to be derived
                    # from the SKU, which shares Spoolman's number space, so an
                    # unmapped gate advertised a plausible but meaningless spool
                    # (#107). What the user asserted and what the tag reported have
                    # to stay distinct; the rest of the SKU parse is kept.
                    gate.spool_id = self._manual_spool_overrides.get(global_gate_index, 0)

                    # Update filament_name with full description if parsed
                    if sku_info["vendor"] and sku_info["series"]:
                        parts = [sku_info["vendor"], sku_info["series"], sku_info["material_type"]]
                        if sku_info["color_name"]:
                            parts.append(sku_info["color_name"])
                        gate.filament_name = " ".join(parts)
                else:
                    # No RFID tag, so nothing to derive an ID from. Keep whatever the
                    # user assigned; this branch used to zero it on every poll, which
                    # is what untagged third-party spools always take.
                    gate.spool_id = self._manual_spool_overrides.get(global_gate_index, 0)

                # The tag parse names the gate; Spoolman only fills what it could not.
                self._apply_spoolman_info(gate)

                unit.gates.append(gate)

                # Create tool with global index (spans across all units)
                # Tool 0 = Unit 0 Gate 0, Tool 4 = Unit 1 Gate 0, etc.
                tool = MmuAceTool()
                tool.name = f"T{global_gate_index}"
                self.ace.tools.append(tool)
                self.ace.ttg_map.append(global_gate_index)

                global_gate_index += 1

            self.ace.units.append(unit)

        # Re-enable if ACE reconnected while it was disabled on the _disable_ace()
        if ace.units and not ace.enabled:
            logging.info("[mmu_ace] ACE reconnected — re-enabling")
            ace.enabled = True

        # A connected ACE ends external spool mode, whatever ext_spool last said.
        if self._update_external_spool(filament_hub):
            self._last_gate_fingerprint = ""  # force the push below

        # Restore the previous tool-to-gate map if it still matches the
        # current topology (same tool count, and every entry points at a gate
        # that still exists). A custom mapping the user set via MMU_TTG_MAP
        # therefore survives status polls, while an actual change in the
        # number of gates (a unit added or removed) cleanly falls back to the
        # 1:1 default that was just rebuilt above. See issue #49.
        if (len(previous_ttg_map) == len(self.ace.ttg_map)
                and all(0 <= gate_index < global_gate_index for gate_index in previous_ttg_map)):
            self.ace.ttg_map = previous_ttg_map

        # Absent means "the hub did not say", not "nothing loaded". Defaulting to
        # "" made every full rebuild assert unloaded and undo what a partial update
        # had just set, roughly every 20s during a print.
        current_filament = filament_hub.get("current_filament")
        self._sync_loaded_gate_from_current_filament(current_filament)

        # Every gate is in place now, so claims that ended this rebuild can be seen.
        self._release_unblocked_gates()

        gates = [g for u in self.ace.units for g in u.gates]
        fingerprint = str([
            (g.index, g.spool_id, g.status, g.material, g.color)
            for g in gates
        ]) + f"|{self.ace.loaded_gate}"

        if fingerprint != self._last_gate_fingerprint:
            self._last_gate_fingerprint = fingerprint
            self._handle_status_update(force=True)

    def _spoolman_support(self) -> str:
        """Happy Hare's off/readonly/push/pull flag, gating the spool picker in
        Mainsail and Fluidd. Nothing inside Rinkhals reads it - only the web UIs -
        so it is derived from whether Moonraker actually has [spoolman] configured
        rather than exposed as yet another option for the user to set.

        Resolved on every call rather than cached: [spoolman] reaches Moonraker via
        moonraker.custom.conf, which process-cfg.py merges last, so this component is
        constructed before the spoolman component exists and a value captured in
        __init__ would be stuck on "off". Deriving it here also avoids hooking
        server:klippy_ready, which issue #141 reports silently breaks ACE RFID
        detection on the next boot. lookup_component is a dict lookup, negligible
        next to the rest of get_status().

        Keyed on *configured*, not *connected*: a flapping Spoolman connection must
        not make the picker appear and disappear in the UI.

        "readonly" rather than "push": we read spool information from Spoolman and
        set its active spool, but never write gate-map data back into Spoolman's
        filament records, which is what "push" means in Happy Hare.
        """
        if self.server.lookup_component("spoolman", None) is None:
            return "off"
        return "readonly"

    def get_status(self) -> MmuAceStatus:

        gates = [gate for gates in [unit.gates for unit in self.ace.units] for gate in gates]
        num_gates = len(gates)
        gate_status = [gate.status for gate in gates]
        gate_filament_name = [gate.filament_name if gate.filament_name else "" for gate in gates]
        gate_material = [gate.material if gate.material else "" for gate in gates]
        gate_color = [rgba_to_hex(gate.color) if gate.color is not None else "000000FF" for gate in gates]
        gate_temperature = [gate.temperature if gate.temperature >= 0 else 0 for gate in gates]
        gate_temperature_min = [gate.temperature_min if hasattr(gate, 'temperature_min') and gate.temperature_min >= 0 else 0 for gate in gates]
        gate_temperature_max = [gate.temperature_max if hasattr(gate, 'temperature_max') and gate.temperature_max >= 0 else 0 for gate in gates]
        gate_spool_id = [gate.spool_id if gate.spool_id >= 0 else 0 for gate in gates]
        gate_speed_override = [gate.speed_override if gate.speed_override >= 0 else 100 for gate in gates]
        gate_vendor = [gate.vendor if hasattr(gate, 'vendor') and gate.vendor else "" for gate in gates]

        # Determine filament_pos based on whether anything is physically loaded.
        # This controls Load/Unload button visibility in Happy Hare GUI.
        # We do NOT require the selected gate to match loaded_gate: the user may have
        # selected a different gate while gate N is still threaded, and the Unload button
        # must still appear so they can retract the loaded filament.
        if self.ace.loaded_gate != TOOL_GATE_UNKNOWN:
            filament_pos = FILAMENT_POS_LOADED
        else:
            filament_pos = FILAMENT_POS_UNLOADED

        filament_name = "Unknown"
        filament_vendor = ""
        filament_material = ""
        filament_color = ""
        active_name = ""
        active_spool_id = -1
        active_temperature = -1

        # Set filament info based on currently selected gate
        if self.ace.gate >= 0 and self.ace.gate < len(gates):
            current_gate = gates[self.ace.gate]
            if current_gate.status == GATE_AVAILABLE or current_gate.status == GATE_AVAILABLE_FROM_BUFFER:
                # Gate has filament - show its info
                filament_name = current_gate.filament_name if current_gate.filament_name else current_gate.material
                filament_vendor = current_gate.vendor if hasattr(current_gate, 'vendor') and current_gate.vendor else ""
                filament_material = current_gate.material if current_gate.material else ""
                filament_color = rgba_to_hex(current_gate.color) if current_gate.color else "000000FF"
                active_name = filament_name or ""
                active_spool_id = current_gate.spool_id if current_gate.spool_id > 0 else -1
                active_temperature = current_gate.temperature if current_gate.temperature > 0 else -1
            elif current_gate.status == GATE_EMPTY:
                # Gate is empty
                filament_name = "Empty"

        # No ACE, external spool in use: report it as the bypass gate. Both web
        # UIs then show the panel enabled with Bypass selected, take the spool
        # colour from Spoolman's active spool, and skip the tool-map step at
        # print start. The ACE's own gate/tool state is left alone, so it is
        # back as it was when the ACE reconnects.
        external = self.ace.external_spool
        gate = TOOL_GATE_BYPASS if external else self.ace.gate
        tool = TOOL_GATE_BYPASS if external else self.ace.tool
        if external:
            loaded = self.ace.external_filament_present
            filament_pos = FILAMENT_POS_LOADED if loaded else FILAMENT_POS_UNLOADED
            # Mainsail reads `filament` as Happy Hare's loaded state.
            filament_name = "Loaded" if loaded else "Unloaded"
            # Happy Hare 4.2 publishes the bypass filament in active_filament,
            # whether or not it is loaded.
            bypass = self.bypass_filament
            filament_vendor = bypass.vendor
            filament_material = bypass.material
            filament_color = bypass.color
            active_name = bypass.filament_name
            active_spool_id = bypass.spool_id
            active_temperature = bypass.temperature

        # Create active_filament status with proper structure
        # empty is True if no filament loaded, False if loaded
        active_filament_status = ActiveFilamentStatus(
            empty=(filament_pos != FILAMENT_POS_LOADED),
            vendor=filament_vendor,
            manufacturer=filament_vendor,  # Same as vendor (alias for Fluidd compatibility)
            material=filament_material,
            color=filament_color,
            filament_name=active_name,
            spool_id=active_spool_id,
            temperature=active_temperature,
        )

        # ACE has no encoder - return null to hide encoder UI completely
        # Fluidd expects null when no encoder is present, not a disabled encoder object
        encoder_status = None

        # Ensure endless_spool_groups has correct length (Fluidd expects array with num_gates entries)
        endless_spool_groups = self.ace.endless_spool_groups
        if len(endless_spool_groups) != num_gates:
            # Fill with zeros if empty or wrong length
            endless_spool_groups = [0] * num_gates

        return MmuAceStatus(
            mmu = MmuStatus(
                enabled = self.ace.enabled or external,
                encoder = encoder_status,
                num_gates = num_gates,
                print_state = self.ace.print_state.value,
                is_paused = self.ace.is_paused,
                is_homed = self.ace.is_homed,
                unit = self.ace.unit,
                gate = gate,
                tool = tool,
                active_filament = active_filament_status,
                num_toolchanges = self.ace.num_toolchanges,
                last_tool = self.ace.last_tool,
                next_tool = self.ace.next_tool,
                toolchange_purge_volume = 0,
                last_toolchange = "",
                operation = self.ace.operation,
                filament = filament_name,  # Calculated from current gate
                filament_position = self.ace.filament.position,
                filament_pos = filament_pos,  # Calculated based on gate status
                filament_direction = self.ace.filament.direction,
                ttg_map = self.ace.ttg_map,
                endless_spool_groups = endless_spool_groups,
                gate_status = gate_status,
                gate_filament_name = gate_filament_name,
                gate_material = gate_material,
                gate_color = gate_color,
                gate_temperature = gate_temperature,
                gate_temperature_min = gate_temperature_min,
                gate_temperature_max = gate_temperature_max,
                gate_spool_id = gate_spool_id,
                gate_speed_override = gate_speed_override,
                gate_vendor = gate_vendor,
                slicer_tool_map = self.get_tools_status(),
                action = self.ace.action,
                has_bypass = external,
                sync_drive = False,
                sync_feedback_enabled = False,
                clog_detection_enabled = False,
                endless_spool_enabled = True,  # Enable endless spool for backup roll functionality
                reason_for_pause = "",
                extruder_filament_remaining = -1,
                spoolman_support = self._spoolman_support(),
                sensors = {},
                espooler_active = "",
                servo = "",
                grip = "",
            ),
            mmu_machine = self.get_machine_status()
        )

    def get_machine_status(self):
        # Fill missing units with a dummy one (Fluidd can't handle null).
        # Up to 4 ACE units (16 colors, e.g. Kobra S1 Max with 4 ACE 2 Pro).
        dummy_unit = MmuUnitStatus(
            name="",
            vendor="",
            version="",
            num_gates=0,
            first_gate=0,
            selector_type="",
            variable_rotation_distances=False,
            variable_bowden_lengths=False,
            require_bowden_move=False,
            filament_always_gripped=False,
            has_bypass=False,
            multi_gear=False,
            dryer_status="stop",
            dryer_temp=0,
            dryer_target_temp=0,
            dryer_remaining=0,
            dryer_humidity=0
        )

        def unit_or_dummy(index: int):
            if len(self.ace.units) > index:
                return self.get_unit_status(self.ace.units[index], index)
            return dummy_unit

        return MmuMachineStatus(
            num_units = len(self.ace.units),
            unit_0 = unit_or_dummy(0),
            unit_1 = unit_or_dummy(1),
            unit_2 = unit_or_dummy(2),
            unit_3 = unit_or_dummy(3),
        )

    def get_unit_status(self, unit: MmuAceUnit, index: int):
        status = MmuUnitStatus(
            name = unit.name,
            vendor = "Anycubic",
            version = "1.0",
            num_gates = len(unit.gates),
            first_gate = sum(len(u.gates) for u in self.ace.units[:index]),
            selector_type = "VirtualSelector",
            variable_rotation_distances = False,
            variable_bowden_lengths = False,
            require_bowden_move = False,
            filament_always_gripped = False,
            # Fluidd draws the bypass spool only when the unit and mmu both say so.
            has_bypass = index == 0 and self.ace.external_spool,
            multi_gear = False,
        )

        # Add dryer status if available
        if hasattr(unit, 'dryer') and unit.dryer:
            status.dryer_status = unit.dryer.get("status", "stop")
            # GoKlipper reports the ACE temperature and humidity on the hub
            # itself (filament_hubs[i].temp / .humidity) and the remaining
            # time as dryer_status.remain_time, in seconds (duration is in
            # minutes). dryer_remaining is in minutes. Older keys kept as
            # fallback.
            temp = getattr(unit, 'temp', None)
            humidity = getattr(unit, 'humidity', None)
            status.dryer_temp = temp if temp is not None else unit.dryer.get("temp", 0)
            status.dryer_target_temp = unit.dryer.get("target_temp", 0)
            remain_seconds = unit.dryer.get("remain_time")
            status.dryer_remaining = (
                -(-int(remain_seconds) // 60) if remain_seconds is not None
                else unit.dryer.get("remaining_time", 0)
            )
            status.dryer_humidity = humidity if humidity is not None else unit.dryer.get("humidity", 0)

        return status

    def get_tools_status(self):
        return MmuSlicerToolMapStatus([self.get_tool_status(tool_index, tool) for tool_index, tool in enumerate(self.ace.tools)])

    def get_tool_status(self, tool_index: int, tool: MmuAceTool):
        # Get gate info from ttg_map
        gate_index = self.ace.ttg_map[tool_index] if tool_index < len(self.ace.ttg_map) else -1

        # Find the gate using cached lookup
        gate = None
        if gate_index >= 0:
            gate_lookup = self._get_gate_by_index(gate_index)
            if gate_lookup:
                unit, gate = gate_lookup

        # Use gate info if available, otherwise use tool defaults
        if gate and gate.status != GATE_EMPTY:
            # Gate has filament - use gate info
            temp = gate.temperature if gate.temperature > 0 else tool.temp
            if temp <= 0 and gate.material:
                temp = get_material_temperature(gate.material)

            return MmuToolStatus(
                material = gate.filament_name if gate.filament_name else tool.material,
                temp = temp,
                name = tool.name,
                in_use = tool.in_use,
            )
        else:
            # Gate is empty - show "Empty" instead of "Unknown"
            return MmuToolStatus(
                material = "Empty",
                temp = 0,  # No temperature for empty gates
                name = tool.name,
                in_use = tool.in_use,
            )

    def update_ttg_map(self, ttg_map: List[int]):
        self.ace.ttg_map = ttg_map
        self._handle_status_update(force=False)  # Debounce for UI edits

    async def update_gate(self,
                          gate_index: int,
                          status: int = GATE_EMPTY,
                          filament_name: str = "Unknown",
                          material: str = "Unknown",
                          color: list[int] = None,
                          temperature: int = -1,
                          spool_id: Optional[int] = None,
                          speed_override: int = -1
                          ):
        """Update a gate. spool_id is tri-state: None leaves the current assignment
        alone (the UIs send single-field edits that carry no SPOOLID), a positive
        value assigns that Spoolman ID, and <= 0 clears the assignment."""
        # Use cached gate lookup
        gate_lookup = self._get_gate_by_index(gate_index)
        if not gate_lookup:
            logging.warning(f"update gate {gate_index} not found")
            return

        unit, gate = gate_lookup

        logging.debug(f"update gate {gate_index} actual values {json.dumps(gate.__dict__)}")

        if color is None:
            color = [0, 0, 0, 0]

        # Before the RFID-lock check on purpose: the lock is right for material,
        # colour and temperature, which stay authoritative from the tag, but the
        # Spoolman ID is not in the tag payload (#141). Delegated rather than just
        # recorded, so a locked gate persists and activates too, not only displays.
        if spool_id is not None:
            if spool_id > 0:
                self.set_manual_spool_id(gate_index, spool_id)
            else:
                self.clear_manual_spool_id(gate_index)

        if gate.rfid == 2:
            logging.warning(f"update gate {gate_index} not allowed, RFID tag is locked")
            return

        logging.debug(f"updating gate {gate_index} (rfid={gate.rfid})")

        # Update local gate values immediately for UI responsiveness
        gate.status = status
        gate.filament_name = filament_name
        gate.material = material
        gate.color = color
        gate.temperature = temperature
        # gate.spool_id is owned by set_manual_spool_id/clear_manual_spool_id above.
        gate.speed_override = speed_override

        # Try to sync with GoKlipper (only works if gate has RFID tag)
        # {"method":"filament_hub/set_filament_info","params":{"color":{"B":65,"G":209,"R":254},"id":0,"index":2,"type":"PLA"},"id":34}
        params = {
            "color": {"R": color[0], "G": color[1], "B": color[2]},
            "id": unit.id, # ace id
            "index": gate.index, # slot index
            "type": material
        }

        try:
            result = await self.printer.send_request("filament_hub/set_filament_info", params)
            if result == "ok":
                logging.info(f"Gate {gate_index} synchronized with GoKlipper/ACE hardware")
            else:
                logging.info(f"Gate {gate_index} updated locally (no RFID tag, cannot sync to hardware)")
        except Exception as e:
            logging.info(f"Gate {gate_index} updated locally (no RFID tag, cannot sync to hardware): {e}")

        # Wait briefly for any pending subscription updates to complete
        await asyncio.sleep(0.1)

        # Trigger UI update with our local values
        self._handle_status_update(force=True)
        logging.debug(f"updated gate {gate_index}: {material} {filament_name}")

    def _sync_spool_store(self, gate_index: int, gate, sku: str):
        """Reconcile one gate against the remembered assignments, once per rebuild.

        Restores an assignment made before a restart once the gate holds the same
        product again, and drops it when the evidence says that spool is gone: a
        different RFID product in the gate, or the gate reading empty for
        spool_forget_after seconds.

        Never raises - this runs inside the ACE status rebuild.
        """
        try:
            store = self._spool_store
            present = gate.status != GATE_EMPTY

            if store.empty_too_long(gate_index, present):
                if gate_index in self._manual_spool_overrides or gate_index in store.entries:
                    logging.info(f"Gate {gate_index}: empty for a while, forgetting its Spoolman ID")
                self._manual_spool_overrides.pop(gate_index, None)
                store.forget(gate_index)
                self._deactivate_if_loaded(gate_index)
                return

            if not present:
                # Whatever comes back is worth another look, even the same roll.
                self._auto_match_seen.pop(gate_index, None)
                return

            saved = store.entries.get(gate_index)
            if gate_index not in self._manual_spool_overrides:
                spool_id = store.restorable(gate_index, sku)
                if not spool_id:
                    if store.cleared_by_user(gate_index, sku):
                        # Unassigned on purpose. Re-matching would re-apply exactly
                        # the mapping the user rejected, so leave it alone until the
                        # spool itself changes.
                        return
                    if (gate_index in store.entries
                            and not store.spool_swapped(gate_index, sku)):
                        # Still believed to hold the remembered spool: its SKU has
                        # gone but not for long enough to trust. A tag that fails
                        # to read looks exactly like this, so wait rather than hand
                        # the gate to the matcher, which could bind another spool.
                        return
                    self._maybe_auto_match(gate_index, gate, sku)
                if spool_id and spool_id in self._manual_spool_overrides.values():
                    # Another gate already claims this spool this session. Two gates
                    # cannot hold one roll, and we cannot tell which is right, so
                    # leave this one unassigned rather than guess.
                    logging.warning(f"Gate {gate_index}: not restoring spool {spool_id}, "
                                    "another gate already claims it")
                    store.forget(gate_index)
                elif spool_id:
                    self._manual_spool_overrides[gate_index] = spool_id
                    logging.info(f"Gate {gate_index}: restored Spoolman ID {spool_id} (same spool as before)")
                    if gate_index == self.ace.loaded_gate:
                        self._spawn(self._activate_spoolman_for_gate(gate_index))
            elif store.spool_swapped(gate_index, sku):
                previous = saved.get("sku", "") if saved else ""
                logging.info(f"Gate {gate_index}: spool changed "
                             f"({previous or 'no tag'} -> {sku or 'no tag'}), "
                             "forgetting its Spoolman ID")
                self._manual_spool_overrides.pop(gate_index, None)
                store.forget(gate_index)
                self._deactivate_if_loaded(gate_index)
                # Offer the new roll now. Waiting for the next rebuild can mean
                # waiting indefinitely: an idle printer sends no hub updates.
                self._maybe_auto_match(gate_index, gate, sku)
        except Exception as e:
            logging.warning(f"[mmu_ace] Spoolman assignment sync failed on gate {gate_index}: {e}")

    def _release_unblocked_gates(self):
        """Let go of every gate parked behind another gate's claim that has ended.

        A gate refused because another gate holds its spool (two rolls with one
        tag) would otherwise wait out TAG_RECHECK_S after that roll is pulled,
        cleared or its tag lost. Pulled, not pushed: the claim is checked here,
        after a rebuild and after a clear, rather than at every place a claim can
        end. Asks nothing of Spoolman; a released gate goes through the per-gate
        sync, which honours a user's clear and a lost tag's grace.
        """
        for gate_index, parked in list(self._parked.items()):
            if parked.blocker is None:
                continue
            if gate_index in self._manual_spool_overrides:
                # Assigned since (by hand, or restored): nothing left to wait for.
                del self._parked[gate_index]
                continue
            gate_lookup = self._get_gate_by_index(gate_index)
            if not gate_lookup:
                continue
            gate = gate_lookup[1]
            if (self._manual_spool_overrides.get(parked.blocker) == parked.spool_id
                    and self._still_holds_its_spool(parked.blocker, gate.sku)):
                continue
            del self._parked[gate_index]
            self._auto_match_seen.pop(gate_index, None)
            self._sync_spool_store(gate_index, gate, gate.sku)

    def _iter_gates(self):
        """Every gate as last reported, with its global index."""
        global_index = 0
        for unit in self.ace.units:
            for gate in unit.gates:
                yield global_index, gate
                global_index += 1

    def _spawn(self, coro):
        """Run a coroutine in the background, keeping a reference until it ends."""
        task = self.eventloop.create_task(coro)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)
        return task

    def _maybe_auto_match(self, gate_index: int, gate, sku: str):
        """Queue an unmapped gate for auto-assignment, if that is switched on.

        Either feature qualifies: spool_auto_match (matching against the Spoolman
        inventory) or sku_spool_id (reading the ID off the tag). They are
        independent, so the tag can be trusted without opting in to guessing. A tag
        that carries an ID decides alone: it is never guessed for, even with
        spool_auto_match on; the inventory is only searched when the tag has none.

        Clamped to the spool actually changing. The rebuild runs constantly during
        a print, and the answer for a given spool cannot change between rebuilds,
        so asking again only costs a Spoolman round trip to be told the same thing
        - or, worse, re-applies a mapping the user has just undone.

        Called from the status rebuild, which is synchronous, so the work itself
        runs as a task. _auto_match_inflight keeps one attempt per gate in flight.
        """
        if not (self._matcher.enabled or self._matcher.sku_spool_id_enabled):
            return
        if self.server.lookup_component("spoolman", None) is None:
            # Auto-match is set in [mmu_ace], Spoolman in its own section, and
            # nothing ties them: matching on with no [spoolman] (or one that
            # failed to load) is a config state, not an outage. Say so once and
            # attempt nothing - there is no request to make and nothing to retry.
            if not self._spoolman_missing_logged:
                self._spoolman_missing_logged = True
                logging.info("[mmu_ace] auto-match is on but Spoolman is not configured "
                             "(no [spoolman] component loaded); no gate can be matched")
            return
        if gate_index in self._auto_match_inflight:
            return
        identity = self._matcher.identity(gate, sku)
        if self._auto_match_seen.get(gate_index) == identity and not self._recheck_due(gate_index):
            return
        self._parked.pop(gate_index, None)
        self._auto_match_seen[gate_index] = identity
        self._auto_match_inflight.add(gate_index)
        self._spawn(self._auto_match_gate(gate_index))

    # How long a refused tag ID is left before Spoolman is asked about it again.
    TAG_RECHECK_S = 300.0
    # How long a gate whose lookup could not reach Spoolman is left before trying
    # again. Shorter than TAG_RECHECK_S: an outage at boot usually ends in seconds.
    SPOOLMAN_RETRY_S = 60.0

    def _park(self, gate_index: int, reason: str, wait_s: float,
              blocker: Optional[int] = None, spool_id: Optional[int] = None):
        self._parked[gate_index] = _ParkedGate(time.monotonic() + wait_s, reason,
                                               blocker, spool_id)
        self._schedule_recheck()

    def _schedule_recheck(self):
        """Have one timer wake for the earliest parked deadline.

        The rebuild re-offers a parked gate once it is due, but an idle printer
        sends no hub updates: a refusal fixed in Spoolman, or an outage over -
        most likely at boot - would leave the gate unassigned until something on
        the hub changed. A later deadline leaves the timer alone; an earlier one
        replaces it.
        """
        if not self._parked:
            return
        due = min(parked.until for parked in self._parked.values())
        if self._recheck_task is not None and self._recheck_at is not None \
                and self._recheck_at <= due:
            return
        if self._recheck_task is not None:
            self._recheck_task.cancel()
        self._recheck_at = due
        self._recheck_task = self._spawn(self._recheck_parked(due))

    async def _recheck_parked(self, due: float):
        """Wait for `due`, then re-offer every gate parked until then."""
        try:
            await self._sleep(max(0.0, due - time.monotonic()))
        except asyncio.CancelledError:
            return
        if self._recheck_at != due:
            return   # superseded by an earlier deadline
        self._recheck_task = None
        self._recheck_at = None
        for gate_index, parked in list(self._parked.items()):
            if parked.until > due:
                continue
            # Out of the table before it is offered: an attempt that fails parks
            # it again with a new deadline, and one the sync never makes (gate
            # emptied, cleared by the user) must not leave a past deadline for
            # the timer to wake for again at once.
            del self._parked[gate_index]
            self._auto_match_seen.pop(gate_index, None)
            gate_lookup = self._get_gate_by_index(gate_index)
            if gate_lookup:
                self._sync_spool_store(gate_index, gate_lookup[1], gate_lookup[1].sku)
        self._schedule_recheck()

    def _recheck_due(self, gate_index: int) -> bool:
        parked = self._parked.get(gate_index)
        return parked is not None and time.monotonic() >= parked.until

    def _note_spoolman_answered(self):
        # Only what a request showed: a lookup can return without asking anything
        # (no material, a cached answer), which says nothing about an outage.
        if not self._matcher.reachable:
            return
        if not self._spoolman_reachable:
            logging.info("[mmu_ace] auto-match: Spoolman is reachable again")
        self._spoolman_reachable = True

    def _note_spoolman_unavailable(self, gate_index: int, error: Exception):
        """Park a gate whose lookup got no answer, logging the outage once."""
        self._park(gate_index, "unreachable", self.SPOOLMAN_RETRY_S)
        if self._spoolman_reachable:
            self._spoolman_reachable = False
            logging.info(f"Gate {gate_index}: auto-match could not reach Spoolman ({error}); "
                         f"retrying every {self.SPOOLMAN_RETRY_S:.0f}s")

    def _gate_still_holding(self, gate_index: int, identity: tuple):
        """The gate as it is now if it still holds what `identity` describes, else None.

        An auto-match awaits Spoolman, and a hub update can land meanwhile. Binding
        the answer to a gate that now holds another roll would attach the old
        tag's spool to the new roll's SKU, and that sticks: the store then agrees
        with the gate, so nothing ever looks swapped.
        """
        gate_lookup = self._get_gate_by_index(gate_index)
        if not gate_lookup:
            return None
        gate = gate_lookup[1]
        if (gate.status == GATE_EMPTY
                or gate_index in self._manual_spool_overrides
                or self._matcher.identity(gate, gate.sku) != identity):
            return None
        return gate

    def _still_holds_its_spool(self, gate_index: int, fallback_sku: str) -> bool:
        """Whether a gate still holds the roll its assignment was made for.

        An empty gate, or one now reading a different SKU than it was bound with,
        has had that roll taken out, so its claim on the spool is stale. The SKU it
        was bound with is compared (fallback_sku if none was recorded), not just
        emptiness: a roll swapped for another leaves the gate full but the old spool
        gone.
        """
        gate_lookup = self._get_gate_by_index(gate_index)
        if not gate_lookup:
            return False
        gate = gate_lookup[1]
        if gate.status == GATE_EMPTY:
            return False
        entry = self._spool_store.entries.get(gate_index) or {}
        recorded_sku = entry.get("sku")
        if gate.sku == (recorded_sku or fallback_sku):
            return True
        if not gate.sku and recorded_sku:
            # A tag that stopped reading is most often a failed RFID read, not a
            # roll taken out. Give it the store's SKU_LOST_GRACE_S, as the gate's
            # own sync does, or one missed read hands the spool to another gate
            # carrying a duplicate tag. Only for a tag the gate was bound with: an
            # untagged gate assigned by hand has nothing to lose, and the tag wins.
            return not self._spool_store.spool_swapped(gate_index, gate.sku)
        return False

    async def _auto_match_gate(self, gate_index: int):
        """Apply whatever the matcher picks for an unmapped gate.

        Everything here is about the gate still being a candidate by the time the
        task runs; which spool it should get is the matcher's decision.
        """
        stale = False
        try:
            if gate_index in self._manual_spool_overrides:
                return
            gate_lookup = self._get_gate_by_index(gate_index)
            if not gate_lookup:
                return
            _, gate = gate_lookup
            if gate.status == GATE_EMPTY:
                return
            # What the gate held when the question was asked; checked again after
            # every await, since the answer is only about this.
            identity = self._matcher.identity(gate, gate.sku)

            # A tag that names its own spool decides alone: the roll says which
            # spool it is, so a refused ID (missing, archived, wrong material) is
            # not second-guessed by picking something similar from the inventory.
            # Refusals are looked at again after TAG_RECHECK_S, since Spoolman may
            # have been fixed meanwhile. The matcher only runs for a tag with no ID.
            if self._matcher.spool_id_from_sku(gate.sku) is not None:
                spool_id = await self._matcher.spool_from_sku(gate, gate_index)
                self._note_spoolman_answered()
                gate = self._gate_still_holding(gate_index, identity)
                if gate is None:
                    stale = True
                    return
                if not spool_id:
                    self._park(gate_index, "refused", self.TAG_RECHECK_S)
                    return
                holder = next((g for g, s in self._manual_spool_overrides.items()
                               if s == spool_id and g != gate_index
                               and self._still_holds_its_spool(g, gate.sku)), None)
                if holder is not None:
                    logging.warning(f"Gate {gate_index}: tag names spool {spool_id}, "
                                    f"but gate {holder} still holds it - leaving unassigned")
                    self._park(gate_index, "refused", self.TAG_RECHECK_S,
                               blocker=holder, spool_id=spool_id)
                    return
                # Otherwise the roll was moved here, and set_manual_spool_id moves
                # the assignment with it.
                self.set_manual_spool_id(gate_index, spool_id)
                return
            # Reading tag IDs is on but this SKU gives none: say why, or a tag the
            # hub reads but never binds leaves nothing in the log to go on.
            # Logged once per spool, like every other outcome here.
            unread = self._matcher.sku_unread_reason(gate.sku)
            if unread:
                logging.info(f"Gate {gate_index}: SKU {gate.sku} carries no spool ID - {unread}")
            if not self._matcher.enabled:
                return
            spool_id = await self._matcher.match(gate, gate_index)
            self._note_spoolman_answered()
            if self._gate_still_holding(gate_index, identity) is None:
                stale = True
                return
            if not spool_id:
                return
            if spool_id in self._manual_spool_overrides.values():
                # Another gate already holds this spool. One roll cannot be in two
                # gates, and assigning it here would silently move it off the other
                # one, leaving that gate untracked - same rule as the restore path.
                logging.warning(f"Gate {gate_index}: auto-match chose spool {spool_id}, "
                                "but another gate already claims it - leaving unassigned")
                return
            self.set_manual_spool_id(gate_index, spool_id)
        except SpoolmanUnavailable as e:
            # Not an answer, so it must not count as one: retry after
            # SPOOLMAN_RETRY_S, or an outage - most likely at boot - would leave
            # the gate unmatched until it is physically changed or Moonraker
            # restarts. Not on every rebuild, which would be a timed-out request
            # and a log line per gate per hub poll for as long as it lasts.
            self._note_spoolman_unavailable(gate_index, e)
        except Exception as e:
            logging.warning(f"[mmu_ace] Auto-match failed on gate {gate_index}: {e}")
            self._auto_match_seen.pop(gate_index, None)
        finally:
            self._auto_match_inflight.discard(gate_index)
            if stale:
                # The gate changed while Spoolman was asked. The rebuild that
                # brought the change skipped this gate (an attempt was in flight),
                # and an idle printer may not send another, so look at it now.
                # _sync_spool_store never raises.
                gate_lookup = self._get_gate_by_index(gate_index)
                if gate_lookup:
                    self._sync_spool_store(gate_index, gate_lookup[1], gate_lookup[1].sku)


    # How long what Spoolman said about a spool is trusted before it is asked again
    # (a rename or recolour there reaches the gate within this), and how long a
    # lookup that failed or found no such spool is left alone.
    SPOOL_INFO_TTL_S = 600.0
    SPOOL_INFO_RETRY_S = 60.0

    @staticmethod
    def _read_spoolman_info(spool: dict) -> dict:
        """The naming fields of a Spoolman spool; empty ones are None."""
        filament = spool.get("filament") or {}
        vendor = ((filament.get("vendor") or {}).get("name") or "").strip()
        name = (filament.get("name") or "").strip()
        return {"vendor": vendor or None, "name": name or None,
                "fetched": time.monotonic()}

    @staticmethod
    def _spoolman_filament_name(vendor: str, name: str) -> str:
        """Vendor and Spoolman's filament name, without repeating the vendor."""
        if vendor and not name.casefold().startswith(vendor.casefold()):
            return f"{vendor} {name}"
        return name

    def _note_spoolman_spool(self, spool: dict):
        """Keep what a spool fetched for any reason says about itself."""
        spool_id = spool.get("id")
        if isinstance(spool_id, int) and spool_id > 0:
            self._spool_info[spool_id] = self._read_spoolman_info(spool)
            self._spool_info_failed_at.pop(spool_id, None)

    def _apply_spoolman_info(self, gate):
        """Fill in what the SKU parse could not name from the bound Spoolman spool.

        The parse comes first: a tag that parses to a vendor and series keeps that
        name. Spoolman supplies the vendor when the parse found none, and the name
        when the parse could not build one - an untagged spool, a third-party tag,
        a vendor code that is not configured. The colour is always the tag's.
        Called on every rebuild, since each one starts the gate over from the hub's
        data, and it also queues the lookup if that is due.
        """
        spool_id = gate.spool_id
        if spool_id <= 0:
            return
        info = self._spool_info.get(spool_id)
        if info:
            named_by_parse = bool(gate.vendor and gate.series)
            if not gate.vendor and info["vendor"]:
                gate.vendor = info["vendor"]
            if not named_by_parse and info["name"]:
                gate.filament_name = self._spoolman_filament_name(gate.vendor, info["name"])
        self._ensure_spoolman_info(spool_id)

    def _ensure_spoolman_info(self, spool_id: int):
        if self.server.lookup_component("spoolman", None) is None:
            return
        now = time.monotonic()
        info = self._spool_info.get(spool_id)
        if info and now - info["fetched"] < self.SPOOL_INFO_TTL_S:
            return
        if spool_id in self._spool_info_inflight:
            return
        failed_at = self._spool_info_failed_at.get(spool_id)
        if failed_at is not None and now - failed_at < self.SPOOL_INFO_RETRY_S:
            return
        self._spool_info_inflight.add(spool_id)
        self._spawn(self._fetch_spoolman_info(spool_id))

    async def _fetch_spoolman_info(self, spool_id: int):
        """Ask Spoolman about one spool, then redraw every gate holding it."""
        try:
            spool = await self._matcher.get_spool(spool_id)
            if spool is None:
                # Gone from Spoolman: back to the parse, and do not ask every poll.
                self._spool_info.pop(spool_id, None)
                self._spool_info_failed_at[spool_id] = time.monotonic()
        except SpoolmanUnavailable as e:
            self._spool_info_failed_at[spool_id] = time.monotonic()
            logging.info(f"Spoolman spool {spool_id}: details unavailable ({e}); "
                         "showing what the tag says")
        except Exception as e:
            self._spool_info_failed_at[spool_id] = time.monotonic()
            logging.warning(f"[mmu_ace] Spoolman details for spool {spool_id} failed: {e}")
        finally:
            self._spool_info_inflight.discard(spool_id)

        if spool_id in self._spool_info:
            for unit in self.ace.units:
                for gate in unit.gates:
                    if gate.spool_id == spool_id:
                        self._apply_spoolman_info(gate)
            self._handle_status_update(force=True)

    def spool_display(self, gate) -> tuple:
        """(vendor, filament name) the Spoolman proxy reports for a gate's spool."""
        sku_info = self.sku_format.parse(gate.sku) if gate.sku else {}
        vendor = sku_info.get("vendor", "Unknown")
        parts = [vendor, sku_info.get("series", ""), gate.material]
        if sku_info.get("color_name"):
            parts.append(sku_info.get("color_name"))
        name = " ".join([p for p in parts if p])

        info = self._spool_info.get(gate.spool_id) if gate.spool_id > 0 else None
        if info:
            named_by_parse = bool(sku_info.get("vendor") and sku_info.get("series"))
            if vendor in ("", "Unknown") and info["vendor"]:
                vendor = info["vendor"]
            if not named_by_parse and info["name"]:
                name = self._spoolman_filament_name(vendor, info["name"])
        return vendor, name

    def _deactivate_if_loaded(self, gate_index: int):
        """Stop tracking against a gate's spool once we no longer believe it is there.

        The evidence says that spool is gone; leaving Spoolman pointed at it keeps
        debiting a spool that is provably not in the gate.
        """
        if gate_index == self.ace.loaded_gate:
            self._spawn(self._activate_spoolman_for_gate(gate_index))

    def _remember_spool_assignment(self, gate_index: int, spool_id: int, sku: str):
        """Record a user-assigned Spoolman ID for a gate.

        A spool is a physical object in exactly one gate, so assigning it here
        removes it from any other gate that still claims it. Without this, two
        gates can hold the same ID and a print that uses both debits one Spoolman
        spool for filament from two different rolls. Moving rather than refusing,
        because the reason you are assigning it here is almost always that you
        physically moved the roll.
        """
        for other in [g for g, s in self._manual_spool_overrides.items()
                      if s == spool_id and g != gate_index]:
            if other == self.ace.loaded_gate:
                # The filament in the toolhead came from that gate, so the roll is
                # most likely still there: Spoolman stops debiting it from here on.
                logging.warning(f"Gate {other}: spool {spool_id} moved to gate {gate_index} "
                                f"while gate {other} is loaded - Spoolman stops tracking "
                                "the loaded filament")
            else:
                logging.info(f"Gate {other}: spool {spool_id} moved to gate {gate_index}, "
                             "clearing the old assignment")
            self._manual_spool_overrides.pop(other, None)
            self._spool_store.forget(other)
            self._deactivate_if_loaded(other)
            # Stop reporting it there too. Nothing rebuilds the gates while the
            # printer is idle, so the old gate would go on showing the spool.
            other_lookup = self._get_gate_by_index(other)
            if other_lookup:
                other_lookup[1].spool_id = 0

        self._manual_spool_overrides[gate_index] = spool_id
        self._spool_store.remember(gate_index, spool_id, sku)
        logging.info(f"Gate {gate_index}: remembered Spoolman ID {spool_id}")

    def _forget_spool_assignment(self, gate_index: int):
        """Drop a gate's user-assigned Spoolman ID, if it has one."""
        forgotten = self._manual_spool_overrides.pop(gate_index, None) is not None
        self._spool_store.forget(gate_index)
        if forgotten:
            logging.info(f"Gate {gate_index}: forgot its Spoolman ID")

    def clear_manual_spool_id(self, gate_index: int) -> bool:
        """Remove a gate's assignment and stop reporting it, effective immediately.

        Mainsail's "reset spool" sends SPOOLID=-1 for this.
        """
        gate_lookup = self._get_gate_by_index(gate_index)
        if not gate_lookup:
            logging.warning(f"clear_manual_spool_id: gate {gate_index} not found")
            return False

        _, gate = gate_lookup
        self._forget_spool_assignment(gate_index)
        # Remember that this was deliberate, so auto-match does not undo it. A
        # wholesale MMU_GATE_MAP RESET=1 deliberately does not do this: that is
        # "start over", not "leave these gates alone".
        self._spool_store.suppress(gate_index, getattr(gate, "sku", "") or "")
        gate.spool_id = 0
        # A gate waiting behind this one's claim need not wait out its timer.
        self._release_unblocked_gates()

        self._handle_status_update(force=True)

        # If this gate is the loaded one, Spoolman is still pointed at the spool we
        # just unassigned; stop tracking against it.
        if gate_index == self.ace.loaded_gate:
            self._spawn(self._activate_spoolman_for_gate(gate_index))

        return True

    def clear_all_manual_spool_ids(self):
        """Drop every assignment, live and persisted (MMU_GATE_MAP RESET=1).

        The store can hold gates that are not in _manual_spool_overrides - entries
        read back from the database before a matching gate appeared. Clearing only
        the live map would let _sync_spool_store restore them on a later rebuild,
        so a reset would not stay reset.
        """
        # A reset is "start over", so gates become matchable again.
        self._auto_match_seen.clear()
        self._parked.clear()
        gates = set(self._manual_spool_overrides) | set(self._spool_store.entries)
        if gates:
            self._forget_all_assignments(gates)
        self._rematch_all_gates()

    def _forget_all_assignments(self, gates):
        for gate_index in sorted(gates):
            self._forget_spool_assignment(gate_index)
            # The loaded gate's spool is still active in Spoolman and nothing
            # claims it now, so stop debiting it - the same reasoning as clearing
            # a single gate, which has always done this.
            self._deactivate_if_loaded(gate_index)
            # Stop reporting it too. Nothing rebuilds the gates while the
            # printer is idle, so without this the map still shows the old
            # spool until the next hub change.
            gate_lookup = self._get_gate_by_index(gate_index)
            if gate_lookup:
                gate_lookup[1].spool_id = 0
        self._handle_status_update(force=True)

    def _rematch_all_gates(self):
        """Offer every gate to the matcher again, now rather than on the next hub change.

        Matching normally runs from the ACE status rebuild, and an idle printer
        sends no status changes, so after a reset the gates stayed unassigned
        until a spool was moved or Moonraker restarted. This runs the same
        per-gate sync the rebuild does, on the gates as last reported.
        """
        if not self.ace.enabled:
            # No hub report yet, so the gates are placeholders; the first
            # rebuild will offer them to the matcher anyway.
            return
        for gate_index, gate in self._iter_gates():
            self._sync_spool_store(gate_index, gate, gate.sku)

    def set_manual_spool_id(self, gate_index: int, spool_id: int) -> bool:
        """Assign a Spoolman database ID to a gate, effective immediately.

        Writing to _manual_spool_overrides alone only takes effect at the next ACE
        status rebuild, up to ~20s later; this also updates the live gate so the UI
        reflects the choice at once. Permitted on RFID-locked gates for the reason
        given in update_gate().
        """
        gate_lookup = self._get_gate_by_index(gate_index)
        if not gate_lookup:
            logging.warning(f"set_manual_spool_id: gate {gate_index} not found")
            return False

        _, gate = gate_lookup
        self._remember_spool_assignment(gate_index, spool_id, gate.sku)
        gate.spool_id = spool_id
        self._apply_spoolman_info(gate)

        self._handle_status_update(force=True)

        # If this gate is already the loaded one, nothing else will fire the
        # loaded-gate change hook, so make Spoolman follow immediately.
        if gate_index == self.ace.loaded_gate:
            self._spawn(self._activate_spoolman_for_gate(gate_index))

        return True

class MmuAcePatcher:

    ace: MmuAce
    ace_controller: MmuAceController
    kobra: Kobra
    _last_ttg_reset_time: float = 0.0

    def __init__(self, config: ConfigHelper):
        self.server = config.get_server()
        self.name = config.get_name()
        self.kobra = self.server.load_component(self.server.config, 'kobra')

        host = config.get("host", None)

        # Seconds a gate must read empty before its assignment is dropped. Defaults
        # to 0, which never drops one: that is what you want when gates hold untagged
        # spools, since there is no SKU to detect a swap with, and it means an
        # assignment never disappears without the user doing something. Opt in by
        # setting a number of seconds, e.g. 300.
        spool_forget_after = config.getfloat(
            "spool_forget_after", MmuAceSpoolStore.DEFAULT_FORGET_AFTER_S
        )
        # Auto-assign an unmapped gate from Spoolman: off (default), unique - only
        # when exactly one spool matches, or latest - break a tie by last_used.
        # Off by default because a wrong match is silent: the next print debits that spool.
        auto_match_mode = config.get("spool_auto_match", "off").strip().lower()
        if auto_match_mode not in MmuAceSpoolMatcher.MODES:
            logging.warning(f"[mmu_ace] Unknown spool_auto_match '{auto_match_mode}', using 'off'. "
                            f"Valid: {', '.join(MmuAceSpoolMatcher.MODES)}")
            auto_match_mode = "off"

        # Read the Spoolman ID off the tag: a comma-separated list of SKU formats
        # - openspool (OS-<id>, OpenCubic firmware), spoolkid_ac (SM<id>, SpoolKid's
        # Anycubic ACE format), anycubic_style (<vendor>H<filament>-<id> on tags you
        # wrote yourself) - or all, or off (default). Unknown names are skipped with
        # a warning. Stock Anycubic SKUs are never read, as their number is a
        # product code (#107).
        sku_spool_id = parse_sku_id_formats(config.get("sku_spool_id", "off"))

        # Vendor codes for anycubic_style SKUs you wrote yourself, e.g. "AT=Atomic,
        # T=Tinmorry". Only those SKUs carry a user vendor code; no other format uses it.
        vendor_prefixes = SkuFormat.parse_prefixes(config.get("sku_vendor_prefixes", ""))
        # One line saying what was actually loaded: the first thing to check when
        # tags are not being bound is whether the setting reached Moonraker at all.
        logging.info(f"[mmu_ace] sku_spool_id: {', '.join(sorted(sku_spool_id)) or 'off'}, "
                     f"spool_auto_match: {auto_match_mode}")

        self.ace_controller = MmuAceController(self.server, host, spool_forget_after=spool_forget_after,
                                               auto_match_mode=auto_match_mode,
                                               sku_spool_id=sku_spool_id,
                                               vendor_prefixes=vendor_prefixes)
        self.ace_controller._on_ace_disabled = self._reset_mmu_status_cache
        # A Spoolman pick for the external spool also sets the printer's own
        # external spool setting (what the slicer and the print checks see, and
        # the touchscreen after a restart). On by default; this printer only.
        if host is None and config.getboolean("external_spool_sync", True):
            self.ace_controller.gkapi = GkapiRpcClient()
        # The bypass follows Spoolman's active spool while the external spool is in use.
        self.server.register_event_handler(
            "spoolman:active_spool_set",
            lambda data: self.ace_controller.on_active_spool_set((data or {}).get("spool_id")))

        # Tracks the single in-flight auto-feed poller (issue #464). patch_print_data
        # runs inside kobra.py's network retry loop, so without tracking, a retried
        # print start would spawn duplicate pollers that all fire FEED_FILAMENT.
        # Initialised before reinit() so the cancel-on-reinit guard can read it
        # safely on the first call (reinit() runs during __init__).
        self._auto_feed_task = None

        # Last mmu/mmu_machine status for diff push
        self._last_pushed_mmu_status: dict = {}

        self.reinit()

        # mmu test enpoints
        self.server.register_endpoint("/server/mmu-ace", ['GET'], self._handle_mmu_request)

        # Spoolman emulation removed - causes system freeze

        # dryer control endpoints
        self.server.register_endpoint("/server/filament_hub/start_drying", ['POST'], self._handle_start_drying)
        self.server.register_endpoint("/server/filament_hub/stop_drying", ['POST'], self._handle_stop_drying)
        self.server.register_endpoint("/server/filament_hub/set_fan_speed", ['POST'], self._handle_set_fan_speed)

        # mmu status update notification
        self.server.register_notification("mmu_ace:status_update", "mmu_ace_status_update")

        # gcode handlers
        for cmd, handler in self._gcode_handlers().items():
            self.register_gcode_handler(cmd, handler)

        self.kobra.register_status_patcher(self.patch_status)

        self.kobra.register_print_data_patcher(self.patch_print_data)

        # Auto-feed at print start (see patch_print_data). On by default; set
        # `auto_feed: False` under [mmu_ace] to leave all loading to the
        # printer, e.g. if it ever feeds at the wrong moment (issue #196).
        self._auto_feed_enabled = config.getboolean("auto_feed", True)

        # Tube-length / push-speed for the auto-feed FEED_FILAMENT command.
        # Defaults are tuned for ACE Pro on Kobra 3 Combo; ACE v1 and other
        # K-series tube lengths can override in moonraker.conf under [mmu_ace]:
        #   auto_feed_length: 80      ; mm
        #   auto_feed_speed:  25      ; mm/s
        # `above=0` makes moonraker reject zero / negative / non-numeric values
        # at startup instead of silently feeding zero mm at print start.
        self._auto_feed_length = config.getfloat(
            "auto_feed_length", ACE_AUTO_FEED_LENGTH_MM, above=0
        )
        self._auto_feed_speed = config.getfloat(
            "auto_feed_speed", ACE_AUTO_FEED_SPEED_MM_S, above=0
        )

        # Add AnycubicSlicerNext to supported slicers
        self.setup_anycubic_slicer()

    def _gcode_handlers(self) -> Dict[str, FlexCallback]:
        """Commands handled here instead of being forwarded to GoKlipper."""
        return {
            "MMU_GATE_MAP": self._on_gcode_mmu_gate_map,
            "MMU_SET_SPOOL": self._on_gcode_mmu_set_spool,
            "MMU_TTG_MAP": self._on_gcode_mmu_ttg_map,
            "MMU_REMAP_TTG": self._on_gcode_mmu_remap_ttg,
            "MMU_ENDLESS_SPOOL": self._on_gcode_mmu_endless_spool,
            "MMU_SELECT": self._on_gcode_mmu_select,
            "MMU_SLICER_TOOL_MAP": self._on_gcode_mmu_slicer_tool_map,
            "MMU_LOAD": self._on_gcode_mmu_load,
            "MMU_UNLOAD": self._on_gcode_mmu_unload,
            "MMU_EJECT": self._on_gcode_mmu_eject,
            "MMU_CHANGE_TOOL": self._on_gcode_mmu_change_tool,
            "MMU_PRELOAD": self._on_gcode_mmu_preload,
            "MMU_UNLOCK": self._on_gcode_mmu_unlock,
            "MMU_HOME": self._on_gcode_mmu_home,
            "MMU_CHECK_GATE": self._on_gcode_mmu_check_gate,
            "MMU_CHECK_GATES": self._on_gcode_mmu_check_gates,
            "MMU_GATE_SKUS": self._on_gcode_mmu_gate_skus,
            "MMU_RECOVER": self._on_gcode_mmu_recover,
            "MMU_DRYER_START": self._on_gcode_dryer_start,
            "MMU_DRYER_STOP": self._on_gcode_dryer_stop,
            "MMU_DRYER_FAN_SPEED": self._on_gcode_dryer_fan_speed,
        }

    def register_gcode_handler(self, cmd, callback: FlexCallback):
        self.kobra.register_gcode_handler(cmd, callback)

    def _get_gcode_arg_str(self, name: str, args: dict[str, str | None]):
        if name in args:
            return args[name]

        raise ValueError(f"param {name} not found on command")

    def _get_gcode_arg_str_def(self, name: str, args: dict[str, str | None], default):
        if name in args:
            return args[name]

        return default

    def _get_gcode_arg_int(self, name: str, args: dict[str, str | None], default: int = None) -> int:
        """Get integer argument from G-code"""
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

    def _get_gcode_arg_float(self, name: str, args: dict[str, str | None], default: float = None) -> float:
        """Get float argument from G-code"""
        if name in args and args[name] is not None:
            try:
                return float(args[name])
            except ValueError:
                if default is not None:
                    return default
                raise ValueError(f"Invalid float for {name}: {args[name]}")
        if default is not None:
            return default
        raise ValueError(f"Required parameter {name} not found")

    async def _on_gcode_mmu_unknown(self, args: dict[str, str | None], delegate):
        pass

    async def _on_gcode_mmu_select(self, args: dict[str, str | None], delegate):
        """Select gate or tool (Happy Hare compatible)"""
        tool = self._get_gcode_arg_int("TOOL", args, default=-1)
        gate = self._get_gcode_arg_int("GATE", args, default=-1)
        bypass = self._get_gcode_arg_int("BYPASS", args, default=0)

        if getattr(self.ace, "external_spool", False):
            if bypass == 1:
                # Already the only choice; nothing to change.
                await self._send_gcode_response("MMU_SELECT: external spool (bypass) is selected")
                return None
            await self._refuse_on_external_spool("MMU_SELECT")
            return None

        if bypass == 1:
            # ACE has no bypass - log warning
            logging.warning("MMU_SELECT BYPASS=1 not supported on ACE hardware")
            return

        if gate >= 0:
            # Direct gate selection
            num_gates = sum(len(unit.gates) for unit in self.ace.units)
            if gate < num_gates:
                self.ace.gate = gate

                # Find tool that maps to this gate (reverse TTG lookup)
                self.ace.tool = -1
                for tool_idx, gate_idx in enumerate(self.ace.ttg_map):
                    if gate_idx == gate:
                        self.ace.tool = tool_idx
                        break

                # Set filament_pos to UNLOADED (selection is not loading, just preparation)
                self.ace.filament.pos = FILAMENT_POS_UNLOADED

                self.ace_controller._handle_status_update(throttle=True)  # Throttle: max 3 updates/sec
                logging.info(f"Selected gate {gate}, tool {self.ace.tool}, filament_pos set to UNLOADED")
            else:
                logging.error(f"Invalid gate {gate}, total gates: {num_gates}")
        elif tool >= 0:
            # Resolve tool to gate via TTG map
            if tool < len(self.ace.ttg_map):
                self.ace.gate = self.ace.ttg_map[tool]
                self.ace.tool = tool

                # Set filament_pos to UNLOADED (selection is not loading, just preparation)
                self.ace.filament.pos = FILAMENT_POS_UNLOADED

                self.ace_controller._handle_status_update(throttle=True)  # Throttle: max 3 updates/sec
                logging.info(f"Selected tool {tool} -> gate {self.ace.gate}, filament_pos set to UNLOADED")
            else:
                logging.error(f"Invalid tool {tool}, total tools: {len(self.ace.ttg_map)}")

    async def _on_gcode_mmu_slicer_tool_map(self, args: dict[str, str | None], delegate):
        """Set slicer tool mapping (Happy Hare compatible)"""
        # Check if this is just a control command (SKIP_AUTOMAP without TOOL)
        if "TOOL" not in args and "SKIP_AUTOMAP" in args:
            logging.info("MMU_SLICER_TOOL_MAP: Skipping automap (control command)")
            return None

        tool = self._get_gcode_arg_int("TOOL", args)
        material = self._get_gcode_arg_str_def("MATERIAL", args, "Unknown")
        color = self._get_gcode_arg_str_def("COLOR", args, None)
        temp = self._get_gcode_arg_int("TEMP", args, default=-1)
        name = self._get_gcode_arg_str_def("NAME", args, f"Tool {tool}")
        used = self._get_gcode_arg_int("USED", args, default=1)

        # Check tool index against maximum limit (memory management)
        if tool >= MAX_TOOLS:
            logging.warning(f"Tool index {tool} exceeds maximum {MAX_TOOLS}, ignoring")
            return None

        # Ensure tool exists (with limit check)
        while len(self.ace.tools) <= tool:
            if len(self.ace.tools) >= MAX_TOOLS:
                logging.error(f"Cannot add tool {tool}, maximum {MAX_TOOLS} reached")
                return None
            new_tool = MmuAceTool()
            new_tool.name = f"T{len(self.ace.tools)}"
            self.ace.tools.append(new_tool)

        # Update tool properties
        self.ace.tools[tool].material = material
        self.ace.tools[tool].temp = temp
        self.ace.tools[tool].name = name
        self.ace.tools[tool].in_use = (used == 1)

        self.ace_controller._handle_status_update(force=False)  # Debounce for batch updates
        logging.info(f"Updated tool {tool}: {material} @ {temp}°C")

    async def _send_gcode_response(self, message: str):
        """Send a response message to the console via notification"""
        try:
            # Send as a gcode_response notification to show in Fluidd console
            self.server.send_event("server:gcode_response", message)
        except Exception as e:
            logging.error(f"Failed to send gcode response: {e}")

    async def _refuse_on_external_spool(self, command: str,
                                        hint: str = "Load and unload it at the extruder.") -> bool:
        """In external spool mode there is no ACE to drive: answer instead of
        heating the nozzle or sending ACE commands to GoKlipper. Returns True
        when the command was answered and must stop here."""
        if not getattr(self.ace, "external_spool", False):
            return False
        message = f"{command}: no ACE connected, the external spool is in use. {hint}"
        logging.info(message)
        await self._send_gcode_response(message)
        return True

    async def _on_gcode_mmu_preload(self, args: dict[str, str | None], delegate):
        """Not an ACE command; registered only to answer in external spool mode."""
        if await self._refuse_on_external_spool("MMU_PRELOAD"):
            return None
        return await delegate()

    async def _on_gcode_mmu_unlock(self, args: dict[str, str | None], delegate):
        """Not an ACE command; registered only to answer in external spool mode."""
        if await self._refuse_on_external_spool("MMU_UNLOCK"):
            return None
        return await delegate()

    async def _ensure_extruder_temp(self, gate: int, min_temp: int = 170) -> bool:
        """Ensure extruder is heated to proper temperature for filament operations.

        Args:
            gate: Gate index (0-7) to get target temperature from
            min_temp: Minimum extrusion temperature (default: 170°C)

        Returns:
            True if temperature is OK, False if error occurred
        """
        try:
            # Query current extruder state
            result = await self.ace_controller.printer.query_objects({
                "extruder": ["temperature", "target"]
            })

            current_temp = result["extruder"]["temperature"]
            target_temp = result["extruder"]["target"]

            # Get gate-specific temperature if available
            gate_temp = min_temp
            gate_lookup = self.ace_controller._get_gate_by_index(gate)
            if gate_lookup:
                unit, gate_obj = gate_lookup
                if gate_obj.temperature > 0:
                    gate_temp = gate_obj.temperature

            # Check if already hot enough (need gate_temp, not just min_temp)
            if current_temp >= gate_temp:
                message = f"Extruder temperature OK: {current_temp:.1f}°C (gate requires {gate_temp}°C)"
                logging.info(message)
                await self._send_gcode_response(message)
                return True

            # Set target temperature if not already set
            if target_temp < gate_temp:
                message = f"Heating extruder to {gate_temp}°C (gate {gate} requires {gate_temp}°C)..."
                logging.info(message)
                await self._send_gcode_response(message)

                # Send M104 to set temperature
                await self.ace_controller.printer.send_gcode(f"M104 S{gate_temp}")

            # Wait for temperature (with timeout) - wait for gate_temp, not min_temp
            message = f"Waiting for extruder to reach {gate_temp}°C (current: {current_temp:.1f}°C)..."
            logging.info(message)
            await self._send_gcode_response(message)

            # Poll temperature until gate_temp reached (max 5 minutes)
            # Adaptive polling: slower when far away, faster when close
            max_wait = 300  # 5 minutes
            elapsed = 0

            while elapsed < max_wait:
                # Check current temperature
                result = await self.ace_controller.printer.query_objects({
                    "extruder": ["temperature"]
                })
                current_temp = result["extruder"]["temperature"]

                if current_temp >= gate_temp:
                    message = f"Extruder ready: {current_temp:.1f}°C"
                    logging.info(message)
                    await self._send_gcode_response(message)
                    return True

                # Adaptive polling interval based on temperature difference
                temp_diff = gate_temp - current_temp
                if temp_diff > 50:
                    poll_interval = 5  # Far away: slow polling (reduces API calls)
                elif temp_diff > 10:
                    poll_interval = 2  # Medium distance: normal polling
                else:
                    poll_interval = 0.5  # Close to target: fast polling (quicker response)

                # Progress update every 10 seconds (independent of poll interval)
                if elapsed % 10 == 0:
                    message = f"Heating... {current_temp:.1f}°C / {gate_temp}°C ({elapsed}s elapsed)"
                    logging.info(message)
                    await self._send_gcode_response(message)

                await asyncio.sleep(poll_interval)
                elapsed += poll_interval

            # Timeout
            message = f"ERROR: Extruder heating timeout after {max_wait}s (current: {current_temp:.1f}°C, target: {gate_temp}°C)"
            logging.error(message)
            await self._send_gcode_response(message)
            return False

        except Exception as e:
            message = f"ERROR: Failed to check/heat extruder: {e}"
            logging.error(message)
            await self._send_gcode_response(message)
            return False

    async def _on_gcode_mmu_load(self, args: dict[str, str | None], delegate):
        """Manual load filament: MMU_LOAD [GATE=0] [LENGTH=100] [SPEED=25]

        Uses GoKlipper's FEED_FILAMENT G-code command internally.
        Automatically heats extruder to proper temperature for selected gate.
        If GATE not specified, uses currently selected gate from MMU_SELECT.
        """
        if await self._refuse_on_external_spool("MMU_LOAD"):
            return None
        gate = self._get_gcode_arg_int("GATE", args, -1)
        length = self._get_gcode_arg_float("LENGTH", args, default=100.0)
        speed = self._get_gcode_arg_float("SPEED", args, default=25.0)

        # Use currently selected gate if no GATE parameter provided
        if gate < 0:
            gate = self.ace.gate
            if gate < 0:
                message = "MMU_LOAD: No gate selected. Use MMU_SELECT GATE=X first or provide GATE parameter"
                logging.error(message)
                await self._send_gcode_response(message)
                return None
            logging.info(f"MMU_LOAD: Using currently selected gate {gate}")

        # Check if a different gate is already loaded - if so, unload it first
        if self.ace.loaded_gate != TOOL_GATE_UNKNOWN and self.ace.loaded_gate != gate:
            message = f"MMU_LOAD: Gate {self.ace.loaded_gate} is currently loaded. Unloading it first before loading gate {gate}..."
            logging.info(message)
            await self._send_gcode_response(message)

            # Call MMU_UNLOAD with the currently loaded gate
            await self._on_gcode_mmu_unload({"GATE": str(self.ace.loaded_gate)}, None)

            # After unload, continue with load of new gate
            message = f"MMU_LOAD: Unload complete. Now loading gate {gate}..."
            logging.info(message)
            await self._send_gcode_response(message)

        # Ensure extruder is heated to proper temperature
        if not await self._ensure_extruder_temp(gate):
            message = "MMU_LOAD: Extruder temperature check failed - aborting"
            logging.error(message)
            await self._send_gcode_response(message)
            return None

        # Determine local gate index (GoKlipper's FEED_FILAMENT uses INDEX 0-3, not global gate)
        ace_id = gate // 4
        local_index = gate % 4

        # Build G-code command for GoKlipper
        gcode = f"FEED_FILAMENT ID={ace_id} INDEX={local_index} LENGTH={int(length)} SPEED={int(speed)}"

        try:
            # Send directly to GoKlipper via G-code
            await self.ace_controller.printer.send_gcode(gcode)

            # Update MMU status after successful load
            self.ace.gate = gate
            self.ace.tool = gate  # Tool = Gate for ACE
            self.ace.loaded_gate = gate  # Track which gate is physically loaded
            self.ace.filament.pos = FILAMENT_POS_LOADED
            self.ace_controller._handle_status_update(force=True)

            # loaded_gate was just set here, so the loaded-gate sync in
            # _sync_loaded_gate_from_current_filament will see no change on the next
            # poll and will not fire. A manual load needs its own activation.
            await self.ace_controller._activate_spoolman_for_gate(gate)

            message = f"MMU_LOAD: Loading {length}mm from gate {gate} (index {local_index}) at {speed}mm/s completed, MMU status updated"
            logging.info(message)
            await self._send_gcode_response(message)
        except Exception as e:
            message = f"MMU_LOAD failed: {e}"
            logging.error(message)
            await self._send_gcode_response(message)

        return None  # Don't execute original command

    async def _on_gcode_mmu_unload(self, args: dict[str, str | None], delegate):
        """Manual unload filament: MMU_UNLOAD [GATE=0] [LENGTH=100] [SPEED=20]

        Uses GoKlipper's UNWIND_FILAMENT or UNWIND_ALL_FILAMENT G-code command internally.
        Automatically heats extruder to min_extrude_temp if needed.
        If GATE not specified, uses UNWIND_ALL_FILAMENT to unload all gates.
        """
        if await self._refuse_on_external_spool("MMU_UNLOAD"):
            return None
        gate = self._get_gcode_arg_int("GATE", args, -1)
        length = self._get_gcode_arg_float("LENGTH", args, default=100.0)
        speed = self._get_gcode_arg_float("SPEED", args, default=20.0)

        # If no gate specified, use UNWIND_ALL_FILAMENT
        if gate < 0:
            logging.info("MMU_UNLOAD: No GATE parameter, using UNWIND_ALL_FILAMENT")

            # Find highest minimum temperature among all loaded gates
            # Since Kobra 3 has no cutter and only unloads by heat, we need
            # the highest temperature to safely unload ALL filaments
            max_min_temp = 170  # Start with min_extrude_temp as fallback
            gates_with_temp = []

            for unit in self.ace.units:
                for gate_obj in unit.gates:
                    # Check if gate has filament loaded (status >= 1)
                    if gate_obj.status >= 1:
                        gate_min_temp = gate_obj.temperature_min if hasattr(gate_obj, 'temperature_min') and gate_obj.temperature_min > 0 else gate_obj.temperature
                        if gate_min_temp > 0:
                            max_min_temp = max(max_min_temp, gate_min_temp)
                            gates_with_temp.append((gate_obj.index, gate_min_temp))

            if gates_with_temp:
                logging.info(f"MMU_UNLOAD: Found loaded gates with temps: {gates_with_temp}, using max={max_min_temp}°C")
            else:
                logging.info(f"MMU_UNLOAD: No gates with temp data, using min_extrude_temp={max_min_temp}°C")

            # Heat to highest minimum temperature
            try:
                result = await self.ace_controller.printer.query_objects({
                    "extruder": ["temperature", "target"]
                })
                current_temp = result["extruder"]["temperature"]

                if current_temp < max_min_temp:
                    message = f"Heating extruder to {max_min_temp}°C (highest min temp of loaded filaments)..."
                    logging.info(message)
                    await self._send_gcode_response(message)
                    await self.ace_controller.printer.send_gcode(f"M104 S{max_min_temp}")

                    # Wait for temperature
                    message = f"Waiting for extruder to reach {max_min_temp}°C (current: {current_temp:.1f}°C)..."
                    logging.info(message)
                    await self._send_gcode_response(message)

                    max_wait = 300  # 5 minutes
                    elapsed = 0

                    while elapsed < max_wait:
                        result = await self.ace_controller.printer.query_objects({
                            "extruder": ["temperature"]
                        })
                        current_temp = result["extruder"]["temperature"]

                        if current_temp >= max_min_temp:
                            message = f"Extruder ready: {current_temp:.1f}°C"
                            logging.info(message)
                            await self._send_gcode_response(message)
                            break

                        # Adaptive polling interval
                        temp_diff = max_min_temp - current_temp
                        if temp_diff > 50:
                            poll_interval = 5
                        elif temp_diff > 10:
                            poll_interval = 2
                        else:
                            poll_interval = 0.5

                        if elapsed % 10 == 0:
                            message = f"Heating... {current_temp:.1f}°C / {max_min_temp}°C ({elapsed}s elapsed)"
                            logging.info(message)
                            await self._send_gcode_response(message)

                        await asyncio.sleep(poll_interval)
                        elapsed += poll_interval

                    if current_temp < max_min_temp:
                        message = f"ERROR: Heating timeout after {max_wait}s (current: {current_temp:.1f}°C, target: {max_min_temp}°C)"
                        logging.error(message)
                        await self._send_gcode_response(message)
                        return None
                else:
                    message = f"Extruder temperature OK: {current_temp:.1f}°C (>= {max_min_temp}°C)"
                    logging.info(message)
                    await self._send_gcode_response(message)

            except Exception as e:
                message = f"ERROR: Failed to check/heat extruder: {e}"
                logging.error(message)
                await self._send_gcode_response(message)
                return None

            try:
                # Unload all filaments
                await self.ace_controller.printer.send_gcode("UNWIND_ALL_FILAMENT")

                # Reset MMU status after unload
                self.ace.gate = -1
                self.ace.tool = -1
                self.ace.loaded_gate = TOOL_GATE_UNKNOWN  # No gate loaded anymore
                self.ace.filament.pos = FILAMENT_POS_UNLOADED
                self.ace_controller._handle_status_update(force=True)

                message = "MMU_UNLOAD: Unloading all filaments completed, MMU status reset"
                logging.info(message)
                await self._send_gcode_response(message)
            except Exception as e:
                message = f"MMU_UNLOAD failed: {e}"
                logging.error(message)
                await self._send_gcode_response(message)

            return None  # Don't execute original command

        # Ensure extruder is heated to gate-specific temperature
        if not await self._ensure_extruder_temp(gate):
            message = "MMU_UNLOAD: Extruder temperature check failed - aborting"
            logging.error(message)
            await self._send_gcode_response(message)
            return None

        # Determine local gate index (GoKlipper's UNWIND_FILAMENT uses INDEX 0-3, not global gate)
        ace_id = gate // 4
        local_index = gate % 4

        # Build G-code command for GoKlipper
        gcode = f"UNWIND_FILAMENT ID={ace_id} INDEX={local_index} LENGTH={int(length)} SPEED={int(speed)}"

        try:
            # Send directly to GoKlipper via G-code
            await self.ace_controller.printer.send_gcode(gcode)

            # Reset MMU status after unload
            self.ace.gate = -1
            self.ace.tool = -1
            self.ace.loaded_gate = TOOL_GATE_UNKNOWN  # No gate loaded anymore
            self.ace.filament.pos = FILAMENT_POS_UNLOADED
            self.ace_controller._handle_status_update(force=True)

            message = f"MMU_UNLOAD: Unloading {length}mm from gate {gate} (index {local_index}) at {speed}mm/s completed, MMU status reset"
            logging.info(message)
            await self._send_gcode_response(message)
        except Exception as e:
            message = f"MMU_UNLOAD failed: {e}"
            logging.error(message)
            await self._send_gcode_response(message)

        return None  # Don't execute original command

    async def _on_gcode_mmu_change_tool(self, args: dict[str, str | None], delegate):
        """MMU_CHANGE_TOOL GATE=<g> | TOOL=<t>: load that gate, unloading the
        loaded one first, which is what MMU_LOAD does.

        Fluidd 1.38's gate menu sends GATE= ("Change tool"). gklib registers no
        MMU_* commands, so without this handler it fails as unknown. TOOL= is
        resolved through the tool-to-gate map, as in Happy Hare.
        """
        num_gates = sum(len(unit.gates) for unit in self.ace.units)
        gate = self._get_gcode_arg_int("GATE", args, default=-1)
        tool = self._get_gcode_arg_int("TOOL", args, default=-1)
        if gate < 0 and tool >= 0:
            if tool < len(self.ace.ttg_map):
                gate = self.ace.ttg_map[tool]
            else:
                await self._send_gcode_response(
                    f"MMU_CHANGE_TOOL: tool {tool} is not in the tool map")
                return None
        if gate < 0:
            await self._send_gcode_response("MMU_CHANGE_TOOL: give GATE=<gate> or TOOL=<tool>")
            return None
        if gate >= num_gates:
            await self._send_gcode_response(
                f"MMU_CHANGE_TOOL: gate {gate} does not exist ({num_gates} gates)")
            return None
        return await self._on_gcode_mmu_load({"GATE": str(gate)}, delegate)

    async def _on_gcode_mmu_eject(self, args: dict[str, str | None], delegate):
        """Manual eject filament: MMU_EJECT GATE=0 [LENGTH=500] [SPEED=20]

        Uses GoKlipper's UNWIND_FILAMENT G-code command internally with longer distance.
        Automatically heats extruder to min_extrude_temp if needed.
        """
        if await self._refuse_on_external_spool("MMU_EJECT"):
            return None
        gate = self._get_gcode_arg_int("GATE", args, -1)
        length = self._get_gcode_arg_float("LENGTH", args, default=500.0)  # Eject more for full removal
        speed = self._get_gcode_arg_float("SPEED", args, default=20.0)

        if gate < 0:
            message = "MMU_EJECT: GATE parameter required (0-7)"
            logging.error(message)
            await self._send_gcode_response(message)
            return None

        # Ensure extruder is heated to minimum temperature for retraction
        if not await self._ensure_extruder_temp(gate):
            message = "MMU_EJECT: Extruder temperature check failed - aborting"
            logging.error(message)
            await self._send_gcode_response(message)
            return None

        # Determine local gate index (GoKlipper's UNWIND_FILAMENT uses INDEX 0-3, not global gate)
        ace_id = gate // 4
        local_index = gate % 4

        # Build G-code command for GoKlipper (EJECT is just UNWIND with longer distance)
        gcode = f"UNWIND_FILAMENT ID={ace_id} INDEX={local_index} LENGTH={int(length)} SPEED={int(speed)}"

        try:
            # Send directly to GoKlipper via G-code
            await self.ace_controller.printer.send_gcode(gcode)

            # Reset MMU status after eject
            self.ace.gate = -1
            self.ace.tool = -1
            self.ace.filament.pos = FILAMENT_POS_UNLOADED
            self.ace_controller._handle_status_update(force=True)

            message = f"MMU_EJECT: Ejecting {length}mm from gate {gate} (index {local_index}) at {speed}mm/s completed, MMU status reset"
            logging.info(message)
            await self._send_gcode_response(message)
        except Exception as e:
            message = f"MMU_EJECT failed: {e}"
            logging.error(message)
            await self._send_gcode_response(message)

        return None  # Don't execute original command

    async def _on_gcode_mmu_home(self, args: dict[str, str | None], delegate):
        """Homing not needed - ACE selector is virtual"""
        # Keep is_homed = False to disable manual load/unload buttons in Fluidd
        # ACE handles filament changes automatically during print
        message = "MMU_HOME: ACE selector is virtual - no homing needed"
        logging.info(message)
        await self._send_gcode_response(message)
        return None  # Don't execute original command

    async def _on_gcode_mmu_check_gate(self, args: dict[str, str | None], delegate):
        """Check a specific gate for filament - ACE detects via RFID automatically"""
        if await self._refuse_on_external_spool("MMU_CHECK_GATE"):
            return None
        gate = self._get_gcode_arg_int("GATE", args, -1)

        # Trigger status update to refresh RFID data
        self.ace_controller._handle_status_update(force=True)

        # Build status message for the specific gate
        if gate >= 0 and gate < len(self.ace.units[0].gates):
            gate_obj = self.ace.units[0].gates[gate]
            if gate_obj.status == GATE_AVAILABLE or gate_obj.status == GATE_AVAILABLE_FROM_BUFFER:
                message = f"MMU_CHECK_GATE: Gate #{gate} - AVAILABLE ({gate_obj.filament_name})"
            elif gate_obj.status == GATE_EMPTY:
                message = f"MMU_CHECK_GATE: Gate #{gate} - EMPTY"
            else:
                message = f"MMU_CHECK_GATE: Gate #{gate} - UNKNOWN"
        else:
            message = f"MMU_CHECK_GATE: ACE detects gates automatically via RFID"

        logging.info(message)
        await self._send_gcode_response(message)
        return None  # Don't execute original command

    async def _on_gcode_mmu_check_gates(self, args: dict[str, str | None], delegate):
        """Check all gates for filament - ACE detects via RFID automatically"""
        if await self._refuse_on_external_spool("MMU_CHECK_GATES"):
            return None

        # Trigger status update to refresh RFID data
        self.ace_controller._handle_status_update(force=True)

        # Build status summary for all gates
        gates_status = []
        for i, gate in enumerate(self.ace.units[0].gates):
            if gate.status == GATE_AVAILABLE or gate.status == GATE_AVAILABLE_FROM_BUFFER:
                gates_status.append(f"Gate #{i}: AVAILABLE ({gate.filament_name})")
            elif gate.status == GATE_EMPTY:
                gates_status.append(f"Gate #{i}: EMPTY")
            else:
                gates_status.append(f"Gate #{i}: UNKNOWN")

        message = f"MMU_CHECK_GATES: ACE RFID Detection - {' | '.join(gates_status)}"
        logging.info(message)
        await self._send_gcode_response(message)
        return None  # Don't execute original command

    async def _on_gcode_mmu_gate_skus(self, args: dict[str, str | None], delegate):
        """List each gate's RFID SKU - the value Spoolman's filament Article number
        needs for spool_auto_match's SKU tier - alongside its material, colour and
        assigned spool, one console line per gate."""
        overrides = self.ace_controller._manual_spool_overrides
        lines = []
        gate_index = 0
        for unit in self.ace.units:
            for local_index, gate in enumerate(unit.gates):
                where = f"Gate #{gate_index} (unit {unit.id} gate {local_index})"
                if gate.status == GATE_EMPTY:
                    lines.append(f"{where}: EMPTY")
                else:
                    sku = gate.sku or "no tag"
                    color = rgba_to_hex(gate.color)[:6] if gate.color else "?"
                    spool_id = overrides.get(gate_index)
                    spool = f"spool {spool_id}" if spool_id else "no spool assigned"
                    lines.append(f"{where}: SKU {sku} - {gate.material} {color}, {spool}")
                gate_index += 1

        if not lines:
            lines.append("no ACE gates reported")
        for line in lines:
            await self._send_gcode_response(f"MMU_GATE_SKUS: {line}")
        return None  # Don't execute original command

    async def _on_gcode_mmu_recover(self, args: dict[str, str | None], delegate):
        """Recover MMU state by refreshing ACE status and RFID data."""
        if await self._refuse_on_external_spool("MMU_RECOVER"):
            return None

        if args:
            unsupported = ", ".join(
                f"{key}={value}" if value is not None else key
                for key, value in sorted(args.items())
            )
            message = (
                f"MMU_RECOVER: unsupported parameters ({unsupported}). "
                "This command only refreshes ACE status. Use MMU_SELECT, MMU_LOAD, or MMU_UNLOAD for manual changes."
            )
            logging.error(message)
            await self._send_gcode_response(message)
            return None

        # Trigger full status update to refresh all ACE data
        self.ace_controller._handle_status_update(force=True)

        # Build recovery status message
        num_available = sum(1 for gate in self.ace.units[0].gates if gate.status in [GATE_AVAILABLE, GATE_AVAILABLE_FROM_BUFFER])
        num_empty = sum(1 for gate in self.ace.units[0].gates if gate.status == GATE_EMPTY)

        message = f"MMU_RECOVER: ACE status refreshed - {num_available} gates available, {num_empty} gates empty"
        logging.info(message)
        await self._send_gcode_response(message)
        return None  # Don't execute original command

    # Triggered on ToolToGate edit in ui
    async def _on_gcode_mmu_ttg_map(self, args: dict[str, str | None], delegate):
        logging.debug(f"handle mmu_ttg_map: {json.dumps(args)}")
        if await self._refuse_on_external_spool("MMU_TTG_MAP", GATE_EDIT_HINT):
            return None

        # Check if this is a reset command
        reset = self._get_gcode_arg_int("RESET", args, default=0)
        if reset == 1:
            # Reset to default: Tool 0 → Gate 0, Tool 1 → Gate 1, etc.
            num_gates = sum(len(unit.gates) for unit in self.ace.units)
            ttg_map = list(range(num_gates))
            logging.info(f"MMU_TTG_MAP: Reset to default {ttg_map}")
            self.ace_controller.update_ttg_map(ttg_map)
            # Block further MAP updates for 2 seconds to prevent Fluidd from re-applying old map
            self._last_ttg_reset_time = time.time()
            await self._note_ttg_map_applies_next_print()
            return None

        # No MAP: show the current map, as Happy Hare does, instead of failing
        # on the missing argument.
        if "MAP" not in args:
            mapping = ", ".join(f"T{tool}>G{gate}" for tool, gate in enumerate(self.ace.ttg_map))
            await self._send_gcode_response(f"MMU_TTG_MAP: {mapping or 'tool map not known yet'}")
            return None

        # Check if we're within cooldown period after a reset
        cooldown_period = 2.0  # seconds
        time_since_reset = time.time() - self._last_ttg_reset_time
        if time_since_reset < cooldown_period:
            logging.info(f"MMU_TTG_MAP: Ignoring MAP update within {cooldown_period}s cooldown after RESET (elapsed: {time_since_reset:.2f}s)")
            return None

        ttg_map_str = self._get_gcode_arg_str("MAP", args)
        num_gates = sum(len(unit.gates) for unit in self.ace.units)
        current_map = list(self.ace.ttg_map)
        try:
            values = [int(value) for value in ttg_map_str.split(",") if value.strip() != ""]
        except ValueError:
            await self._send_gcode_response(f"MMU_TTG_MAP: MAP={ttg_map_str} is not a list of gate numbers")
            return None
        invalid = [gate for gate in values if not 0 <= gate < num_gates]
        if invalid:
            await self._send_gcode_response(
                f"MMU_TTG_MAP: gate {', '.join(str(g) for g in invalid)} does not exist "
                f"(gates are 0 to {num_gates - 1}). The tool map was not changed."
            )
            return None
        if current_map and len(values) > len(current_map):
            await self._send_gcode_response(
                f"MMU_TTG_MAP: MAP has {len(values)} entries but there are only "
                f"{len(current_map)} tools. The tool map was not changed."
            )
            return None
        # A partial MAP sets the first tools and keeps the rest. Storing it as-is
        # left the map shorter than the tool list: a print started before the
        # next ACE poll failed indexing it, and the poll itself then threw the map
        # away because its length no longer matched (#131, where MAP=0,2 was used
        # on a four-gate ACE).
        ttg_map = values + current_map[len(values):]
        self.ace_controller.update_ttg_map(ttg_map)
        await self._note_ttg_map_applies_next_print()

    # Triggered when a gate is picked in Mainsail's Tool Mapping dialog (#239)
    async def _on_gcode_mmu_remap_ttg(self, args: dict[str, str | None], delegate):
        """MMU_REMAP_TTG TOOL=<t> GATE=<g> maps one tool. In Happy Hare,
        MMU_TTG_MAP is an alias of this command, so without TOOL/GATE it takes
        RESET and MAP the same way."""
        if await self._refuse_on_external_spool("MMU_REMAP_TTG", GATE_EDIT_HINT):
            return None
        if "TOOL" not in args and "GATE" not in args:
            return await self._on_gcode_mmu_ttg_map(args, delegate)

        try:
            tool = self._get_gcode_arg_int("TOOL", args)
            gate = self._get_gcode_arg_int("GATE", args)
        except ValueError as e:
            await self._send_gcode_response(f"MMU_REMAP_TTG: {e}. The tool map was not changed.")
            return None

        num_gates = sum(len(unit.gates) for unit in self.ace.units)
        ttg_map = list(self.ace.ttg_map)
        if not ttg_map:
            await self._send_gcode_response(
                "MMU_REMAP_TTG: the tool map is not known yet (waiting for the ACE). "
                "The tool map was not changed."
            )
            return None
        if not 0 <= tool < len(ttg_map):
            await self._send_gcode_response(
                f"MMU_REMAP_TTG: tool {tool} does not exist (tools are 0 to {len(ttg_map) - 1}). "
                f"The tool map was not changed."
            )
            return None
        if not 0 <= gate < num_gates:
            await self._send_gcode_response(
                f"MMU_REMAP_TTG: gate {gate} does not exist (gates are 0 to {num_gates - 1}). "
                f"The tool map was not changed."
            )
            return None

        # No reset cooldown here: it guards against Fluidd re-sending its old
        # MAP after a RESET, not against a gate the user just picked.
        ttg_map[tool] = gate
        logging.info(f"MMU_REMAP_TTG: tool {tool} -> gate {gate}, map {ttg_map}")
        self.ace_controller.update_ttg_map(ttg_map)
        await self._note_ttg_map_applies_next_print()
        return None

    async def _note_ttg_map_applies_next_print(self):
        """The tool-to-gate map reaches GoKlipper once, at print start (see
        patch_print_data). Changing it while a print is running only changes
        Rinkhals' own state, which the API then reports as if it had applied.
        Say so in the console instead of letting it look applied (#131)."""
        try:
            result = await self.ace_controller.printer.query_objects({"print_stats": ["state"]})
            state = str(((result or {}).get("print_stats") or {}).get("state", "") or "").lower()
        except Exception as e:
            logging.debug(f"MMU_TTG_MAP: could not read print state: {e}")
            return
        if state in ("printing", "paused"):
            await self._send_gcode_response(
                "MMU_TTG_MAP: the new tool map applies from the next print. "
                "The print that is running keeps the gate mapping it started with."
            )

    # Triggered on ToolToGate edit in ui
    async def _on_gcode_mmu_endless_spool(self, args: dict[str, str | None], delegate):
        """Configure endless spool groups (Happy Hare compatible)"""
        if await self._refuse_on_external_spool("MMU_ENDLESS_SPOOL", GATE_EDIT_HINT):
            return None
        logging.debug(f"handle _on_gcode_mmu_endless_spool: {json.dumps(args)}")
        num_gates = sum(len(unit.gates) for unit in self.ace.units)

        # Mainsail's Tool Mapping Reset sends this alongside MMU_TTG_MAP RESET=1
        # (#239). Every gate in one group is what Rinkhals reports by default.
        if self._get_gcode_arg_int("RESET", args, default=0) == 1:
            self.ace.endless_spool_groups = [0] * num_gates
            self.ace_controller._handle_status_update(force=False)
            logging.info(f"Endless spool groups reset: {self.ace.endless_spool_groups}")
            return None

        if "GROUPS" not in args:
            await self._send_gcode_response(
                'MMU_ENDLESS_SPOOL: give GROUPS="g0,g1,..." (one group per gate) or RESET=1.'
            )
            return None

        groups_str = self._get_gcode_arg_str("GROUPS", args) or ""
        logging.debug(f"handle _on_gcode_mmu_endless_spool groups_str: {groups_str}")

        # Parse groups: "0,0,1,1" means gate 0+1 are group 0, gate 2+3 are group 1
        # Handle empty strings (e.g., ",,0" becomes [0, 0, 0])
        try:
            groups = [int(g) if g.strip() else 0 for g in groups_str.split(",")]
        except ValueError:
            await self._send_gcode_response(
                f"MMU_ENDLESS_SPOOL: GROUPS={groups_str} is not a list of group numbers. "
                f"The groups were not changed."
            )
            return None

        if len(groups) != num_gates:
            logging.error(f"GROUPS length {len(groups)} != num_gates {num_gates}")
            await self._send_gcode_response(
                f"MMU_ENDLESS_SPOOL: GROUPS needs {num_gates} entries, one per gate, "
                f"got {len(groups)}. The groups were not changed."
            )
            return None

        self.ace.endless_spool_groups = groups
        self.ace_controller._handle_status_update(force=False)  # Debounce

        logging.info(f"Endless spool groups updated: {groups}")

    # Triggered on spool edit in ui
    async def _on_gcode_mmu_gate_map(self, args: dict[str, str | None], delegate):
        """MMU_GATE_MAP, in every form the shipped web UIs send.

        Fluidd 1.35.0 sends the Happy Hare dict:
            MMU_GATE_MAP MAP="{0: {'spool_id': 16, ...}}" QUIET=1
        Mainsail 2.17.0 sends flat arguments, both a full spool pick and
        single-field edits:
            MMU_GATE_MAP GATE=0 SPOOLID=16 NAME="..." MATERIAL="..." COLOR="..." TEMP=240 QUIET=1
            MMU_GATE_MAP GATE=0 NAME="Renamed" QUIET=1
            MMU_GATE_MAP GATE=0 SPOOLID=-1 QUIET=1
        Both send MMU_GATE_MAP RESET=1.

        Only MAP= used to be read, so every Mainsail form failed with "param MAP not
        found on command" and RESET=1 failed the same way (issue #141). Note this was
        never a kobra.py shlex.split() problem: Fluidd's MAP= value is quoted and
        survives tokenising intact, and Mainsail's flat form parses fine - the
        handler simply did not look at those arguments.
        """
        logging.debug(f"handle mmu_gate_map: {json.dumps(args)}")

        # Tested for the value, not just presence, matching _on_gcode_mmu_ttg_map:
        # RESET=0 is a legitimate "not a reset" and must not wipe every assignment.
        reset = self._get_gcode_arg_int("RESET", args, default=0) == 1
        # The gates shown without an ACE are placeholders: a spool assigned to
        # one would be remembered and could bind to whatever roll sits in that
        # gate when the ACE comes back. A full reset is still allowed.
        if not reset and await self._refuse_on_external_spool("MMU_GATE_MAP", GATE_EDIT_HINT):
            return None

        if reset:
            # Only the Spoolman assignments are ours to reset. Everything else in the
            # gate map (status, material, colour, temperature) is rebuilt from the
            # ACE hub on the next poll, so clearing it here would be undone in ~20s.
            self.ace_controller.clear_all_manual_spool_ids()
            return

        if "GATE" in args:
            await self._handle_gate_map_flat_args(args)
            return

        if "MAP" not in args:
            raise ValueError("MMU_GATE_MAP requires MAP=, GATE= or RESET=1")

        gate_map_str = self._get_gcode_arg_str("MAP", args)
        logging.debug(f"handle mmu_gate_map gate_map_str: {gate_map_str}")
        gate_map = ast.literal_eval(gate_map_str)
        logging.debug(f"handle mmu_gate_map gate_map: {json.dumps(gate_map)}")

        for key, value in gate_map.items():
            gate_index = int(key)

            logging.debug(f"try update gate {key}: {json.dumps(value)}")

            # Handled separately, and never passed to update_gate, for the reason
            # in _apply_spool_id_arg.
            self._apply_spool_id_arg(gate_index, value.get("spool_id"))

            await self.ace_controller.update_gate(
                gate_index = gate_index,
                status = value["status"],
                filament_name = value["name"],
                material = value["material"],
                color = hex_to_rgba(value["color"]),
                temperature = value["temp"],
                spool_id = None,
                speed_override = value["speed_override"],
            )

    def _apply_spool_id_arg(self, gate_index: int, requested: Optional[int]):
        """Apply a spool_id that arrived in a gate-map command.

        Fluidd commits the whole gate map on every edit, not just the gate touched,
        so untouched gates echo their own values straight back. Three echoes have
        to be recognised:

        - the gate already holds exactly this assignment
        - the gate holds none and the value mirrors the id we report
        - the gate holds none and the value is the 0 we report for "unassigned"

        Acting on any of them would push status per gate and re-activate Spoolman
        for the loaded one to write what is already in place. On the last it would
        also record a deliberate clear, stopping the gate auto-matching again.

        Routed through set/clear rather than update_gate so a real change also
        persists and activates immediately when the gate is the loaded one.
        """
        if requested is None:
            return

        try:
            requested = int(requested)
        except (TypeError, ValueError):
            logging.warning(f"Gate {gate_index}: ignoring non-numeric spool_id {requested!r}")
            return

        if requested <= 0:
            if self.ace_controller._manual_spool_overrides.get(gate_index) is None:
                # The third echo above, not a request to clear.
                logging.debug(f"Gate {gate_index}: ignoring echoed spool_id {requested} "
                              "(gate has no assignment to clear)")
                return
            self.ace_controller.clear_manual_spool_id(gate_index)
            return

        gate_lookup = self.ace_controller._get_gate_by_index(gate_index)
        if gate_lookup is None:
            return
        _, gate = gate_lookup

        current = self.ace_controller._manual_spool_overrides.get(gate_index)

        if current == requested:
            # The first echo above.
            logging.debug(f"Gate {gate_index}: spool {requested} already assigned, nothing to do")
            return

        if current is None and requested == gate.spool_id:
            logging.debug(
                f"Gate {gate_index}: ignoring echoed spool_id {requested} "
                "(matches the value we reported, no assignment of its own)"
            )
            return

        self.ace_controller.set_manual_spool_id(gate_index, requested)

    async def _on_gcode_mmu_set_spool(self, args: dict[str, str | None], delegate):
        """Assign a Spoolman ID to a gate: MMU_SET_SPOOL GATE=<n> SPOOLID=<id>

        Does the same job as the UI's spool picker, for the console, macros and
        slicer start-gcode. A non-positive SPOOLID clears the assignment.
        """
        if await self._refuse_on_external_spool("MMU_SET_SPOOL", GATE_EDIT_HINT):
            return None
        try:
            gate_index = self._get_gcode_arg_int("GATE", args)
            spool_id = self._get_gcode_arg_int("SPOOLID", args)
        except ValueError:
            message = ("MMU_SET_SPOOL: requires GATE=<n> SPOOLID=<id>, both integers "
                       "(note: no space after '=')")
            logging.error(message)
            await self._send_gcode_response(message)
            return None

        if spool_id > 0:
            ok = self.ace_controller.set_manual_spool_id(gate_index, spool_id)
            message = (f"Gate {gate_index} assigned Spoolman ID {spool_id}" if ok
                       else f"MMU_SET_SPOOL: gate {gate_index} not found")
        else:
            ok = self.ace_controller.clear_manual_spool_id(gate_index)
            message = (f"Gate {gate_index} Spoolman assignment cleared" if ok
                       else f"MMU_SET_SPOOL: gate {gate_index} not found")

        logging.info(message)
        await self._send_gcode_response(message)
        return None

    async def _handle_gate_map_flat_args(self, args: dict[str, str | None]):
        """Single-gate MMU_GATE_MAP with flat arguments (Mainsail).

        Only the fields actually present are changed. Anything absent is read back
        off the live gate and passed through unchanged - Mainsail never sends a
        status field, and letting update_gate's GATE_EMPTY default through would
        mark a loaded gate empty every time the user picked a spool.
        """
        gate_index = self._get_gcode_arg_int("GATE", args)

        gate_lookup = self.ace_controller._get_gate_by_index(gate_index)
        if not gate_lookup:
            raise ValueError(f"MMU_GATE_MAP: gate {gate_index} not found")
        _, gate = gate_lookup

        # Handled on its own rather than through update_gate, so a single-field
        # edit cannot turn the gate's echoed spool_id into a fresh assignment.
        if "SPOOLID" in args:
            self._apply_spool_id_arg(gate_index, args.get("SPOOLID"))

        field_keys = ("NAME", "MATERIAL", "COLOR", "TEMP", "STATUS", "SPEED_OVERRIDE")
        if not any(key in args for key in field_keys):
            return

        color = gate.color
        raw_color = self._get_gcode_arg_str_def("COLOR", args, None)
        if raw_color:
            # A bare "COLOR" with no value parses to None. Keep the current colour
            # rather than failing the whole command and losing the NAME/TEMP edits
            # that came with it.
            color = hex_to_rgba(raw_color)

        await self.ace_controller.update_gate(
            gate_index = gate_index,
            status = self._get_gcode_arg_int("STATUS", args, default=gate.status),
            filament_name = self._get_gcode_arg_str_def("NAME", args, gate.filament_name),
            material = self._get_gcode_arg_str_def("MATERIAL", args, gate.material),
            color = color,
            temperature = self._get_gcode_arg_int("TEMP", args, default=gate.temperature),
            spool_id = None,  # already handled above
            speed_override = self._get_gcode_arg_int("SPEED_OVERRIDE", args, default=gate.speed_override),
        )

    async def _on_gcode_dryer_start(self, args: dict[str, str | None], delegate):
        """Start dryer: MMU_DRYER_START UNIT=0 DURATION=120 [TEMP=45] [FAN_SPEED=0]

        TEMP is optional and defaults to 45°C (suitable for PLA).
        Use 55°C for PETG, 65°C for ABS.
        """
        if await self._refuse_on_external_spool("MMU_DRYER_START"):
            return None
        unit = self._get_gcode_arg_int("UNIT", args, default=0)
        duration = self._get_gcode_arg_int("DURATION", args)  # minutes
        temp = self._get_gcode_arg_int("TEMP", args, default=45)  # Temperature °C (default: PLA)
        fan_speed = self._get_gcode_arg_int("FAN_SPEED", args, default=0)  # Fan speed

        params = {
            "id": unit,
            "duration": duration,
            "temp": temp,
            "fan_speed": fan_speed
        }

        try:
            await self.ace_controller.printer.send_request(
                "filament_hub/start_drying",
                params
            )
            logging.info(f"Started dryer on unit {unit} for {duration} minutes")
        except Exception as e:
            logging.error(f"Dryer start failed: {e}")

    async def _on_gcode_dryer_stop(self, args: dict[str, str | None], delegate):
        """Stop dryer: MMU_DRYER_STOP UNIT=0"""
        if await self._refuse_on_external_spool("MMU_DRYER_STOP"):
            return None
        unit = self._get_gcode_arg_int("UNIT", args, default=0)

        try:
            await self.ace_controller.printer.send_request(
                "filament_hub/stop_drying",
                {"id": unit}
            )
            logging.info(f"Stopped dryer on unit {unit}")
        except Exception as e:
            logging.error(f"Dryer stop failed: {e}")

    async def _on_gcode_dryer_fan_speed(self, args: dict[str, str | None], delegate):
        """Adjust fan: MMU_DRYER_FAN_SPEED UNIT=0 SPEED=4000"""
        if await self._refuse_on_external_spool("MMU_DRYER_FAN_SPEED"):
            return None
        unit = self._get_gcode_arg_int("UNIT", args, default=0)
        speed = self._get_gcode_arg_int("SPEED", args)

        try:
            await self.ace_controller.printer.send_request(
                "filament_hub/set_fan_speed",
                {"id": unit, "fan_speed": speed}
            )
            logging.info(f"Set dryer fan speed to {speed} RPM on unit {unit}")
        except Exception as e:
            logging.error(f"Fan speed change failed: {e}")

    def reinit(self):

        # Cancel any in-flight auto-feed poller before swapping self.ace --
        # otherwise an old task would keep polling against the fresh MmuAce
        # and could fire FEED_FILAMENT after the state reset. Symmetric to
        # the cancel-on-retry guard inside patch_print_data; same risk shape,
        # just at the reinit boundary instead of the network-retry boundary.
        if self._auto_feed_task is not None and not self._auto_feed_task.done():
            logging.info("reinit: cancelling stale auto-feed task")
            self._auto_feed_task.cancel()
            self._auto_feed_task = None

        # Clear the MMU status diff cache too, so the first push after a
        # reinit forwards a full snapshot instead of diffing against
        # values captured before the reset (see patch_status()).
        self._reset_mmu_status_cache()

        self.ace = MmuAce()
        self.ace_controller.set_ace(self.ace)

        # "configfile": {
        #     "config": {
        #         "mmu": {
        #             "gate_homing_endstop": "",
        #             "extruder_homing_endstop": "",
        #             "extruder_force_homing": False,
        #             "t_macro_color": "slicer",
        #         }
        #     }
        # },
        # "save_variables": {
        #     "vaariables": {
        #         "mmu_calibration_bowden_lengths": [],
        #         "mmu_state_filament_remaining": 0,
        #         "mmu_state_filament_remaining_color": ""
        #     }
        # }

        # Sub components
        # self.selector.reinit()

    def get_status(self) -> dict:
        return asdict(self.ace_controller.get_status())

    def _reset_mmu_status_cache(self):
        """Clear the subscription diff cache (see patch_status()).
        Called from reinit() and wired as MmuAceController's
        ACE-disable callback so that whichever path resets ACE
        state, the next status push forwards a full MMU snapshot
        instead of comparing against values captured before the
        reset."""
        self._last_pushed_mmu_status = {}

    def patch_status(self, status: dict, is_subscription_update: bool = False,
                     requested=None):
        """Merge MMU objects into a status dict.

        requested is the set of object names the client asked for, on the
        query/subscribe response path. None means "unknown, add everything"
        (the historical behaviour); an empty collection adds nothing.

        Only objects that are actually handed to a client may update the diff
        cache. A client that polls objects/query without asking for mmu (Panda
        Breath, Home Assistant) used to advance the cache on every poll without
        anyone receiving the value, which could swallow a pending change for
        the clients that are subscribed to mmu (issues #140, #125).
        """

        # Fresh copies: status values can end up in caches that update in place.
        mmu_status = {**self.get_status(),
                      **{name: dict(value) for name, value in MMU_SOFTWARE_VARS_STATUS.items()}}

        # return the full, current status
        if not is_subscription_update:
            for key, value in mmu_status.items():
                if requested is not None and key not in requested:
                    continue
                status[key] = value
                # The diff cache stands for what every subscriber was last
                # pushed, but this response goes to one client. Writing the
                # value into the cache would let the next push skip it, so
                # subscribers that did not ask would never see the change
                # (#125). Leaving the cache alone would let this client get
                # stuck on the queried value if the state later reverts.
                # Forgetting the key does both: the next push sends the
                # current value to everyone, at worst once more than needed.
                if self._last_pushed_mmu_status.get(key) != value:
                    self._last_pushed_mmu_status.pop(key, None)
            return status

        # Subscription-update when changed
        for key, value in mmu_status.items():
            if self._last_pushed_mmu_status.get(key) != value:
                status[key] = value
                self._last_pushed_mmu_status[key] = value

        return status

    def patch_print_data(self, print_data: dict):

        # ── ext_spool auto-detect (Kobra 3 / Kobra 3 Combo) ──────────
        # Fix for issue 433 / 448: Disable T0 and ACM files when no ACE hub is connected.
        import os as _os

        def _toggle_tools_in_gcode(filepath: str, disable: bool):
            try:
                with open(filepath, 'r+b') as f:
                    for _ in range(2000):  # Scans first 2000 lines (very fast)
                        pos = f.tell()
                        line = f.readline()
                        if not line:
                            break
                        stripped = line.lstrip()

                        if disable:
                            if stripped == b'T0\n' or stripped == b'T0\r\n' or stripped.startswith(b'T0 '):
                                idx = line.find(b'T0')
                                f.seek(pos + idx)
                                f.write(b';T')
                                f.readline()  # consume the rest of the line
                                logging.info(f"[ext_spool] Disabled T0 at offset {pos + idx}")
                        else:
                            if stripped == b';T\n' or stripped == b';T\r\n' or stripped.startswith(b';T '):
                                idx = line.find(b';T')
                                f.seek(pos + idx)
                                f.write(b'T0')
                                f.readline()  # consume the rest of the line
                                logging.info(f"[ext_spool] Restored T0 at offset {pos + idx}")
            except Exception as e:
                logging.error(f"[ext_spool] Failed to toggle T0 in {filepath}: {e}")

        try:
            filename = print_data.get('filename')
            if filename:
                gcode_path = _os.path.join('/userdata/app/gk/printer_data/gcodes', filename.lstrip('/'))
                if _os.path.exists(gcode_path):
                    base_name, _ = _os.path.splitext(gcode_path)
                    acm_path = base_name + '.acm'
                    acm_dis_path = base_name + '.acm.disabled'

                    if self.ace.enabled:
                        if _os.path.exists(acm_dis_path):
                            _os.rename(acm_dis_path, acm_path)
                            logging.info(f"[ext_spool] Restored ACM metadata {acm_path}")
                        _toggle_tools_in_gcode(gcode_path, disable=False)
                    else:
                        if _os.path.exists(acm_path):
                            _os.rename(acm_path, acm_dis_path)
                            logging.info(f"[ext_spool] Disabled ACM metadata {acm_path}")
                        _toggle_tools_in_gcode(gcode_path, disable=True)
        except Exception as e:
            logging.error(f"[ext_spool] auto-detect error: {e}", exc_info=True)
        # ── end ext_spool auto-detect ─────────────────────────────────

        # add gate mapping for multi color printing
        if self.ace.enabled and "ams_settings" not in print_data:

            # The tools this file actually uses, from the trailer the metadata
            # preprocessor writes at upload. None when there is no trailer.
            filename = (print_data or {}).get("filename") or ""
            used_tools = _read_referenced_tools(os.path.join(ACE_GCODE_DIR, filename.lstrip("/")))

            mapping = []
            # (tool, gate, reason) for every tool left out of the mapping below
            unmapped_tools = []
            for tool_index, tool in enumerate(self.ace.tools):
                gate_index = self.ace.ttg_map[tool_index]

                # Multi-unit support: find correct unit and gate
                current_gate_index = gate_index
                unit = None
                gate = None

                for u in self.ace.units:
                    num_gates = len(u.gates)
                    if current_gate_index < num_gates:
                        unit = u
                        gate = u.gates[current_gate_index]
                        break
                    current_gate_index -= num_gates

                if not gate:
                    logging.error(f"Invalid gate_index {gate_index} for tool {tool_index}")
                    unmapped_tools.append((tool_index, gate_index, "does not exist"))
                    continue

                # Only add mapping for gates with filament (status >= 1)
                # Empty gates (status == 0) should not be in the mapping to prevent GoKlipper errors
                if gate.status < 1:
                    logging.info(f"Skipping empty gate {gate_index} (tool {tool_index}) in ams_box_mapping")
                    unmapped_tools.append((tool_index, gate_index, "is empty"))
                    continue

                # Add primary gate mapping
                # paint_index = order of colors in object (0, 1, 2, ...)
                # ams_index = physical gate number (can be any gate)
                mapping.append({
                    "paint_index": tool_index,
                    "ams_index": gate_index,
                    "paint_color": gate.color,
                    "ams_color": gate.color,
                    "material_type": gate.material
                })

                logging.info(f"Mapping: paint_index {tool_index} (T{tool_index}) → ams_index {gate_index} ({gate.filament_name})")

                # Add backup gates from endless spool groups
                if gate_index < len(self.ace.endless_spool_groups):
                    endless_spool_group = self.ace.endless_spool_groups[gate_index]

                    # Find all other gates in the same endless spool group
                    for backup_gate_index, backup_group in enumerate(self.ace.endless_spool_groups):
                        if backup_gate_index != gate_index and backup_group == endless_spool_group and endless_spool_group > 0:
                            # Find backup gate info
                            backup_current_gate_index = backup_gate_index
                            backup_gate = None
                            for u in self.ace.units:
                                num_gates = len(u.gates)
                                if backup_current_gate_index < num_gates:
                                    backup_gate = u.gates[backup_current_gate_index]
                                    break
                                backup_current_gate_index -= num_gates

                            if backup_gate:
                                # Add backup gate with same paint_index (same color) but different ams_index (gate)
                                mapping.append({
                                    "paint_index": tool_index,
                                    "ams_index": backup_gate_index,
                                    "paint_color": backup_gate.color,
                                    "ams_color": backup_gate.color,
                                    "material_type": backup_gate.material
                                })
                                logging.info(f"Endless Spool: paint_index {tool_index} (T{tool_index}) can use Gate {backup_gate_index} as backup for Gate {gate_index} (group {endless_spool_group})")


            # A tool the print uses but that we left out of the mapping is only
            # discovered by GoKlipper at that tool's first change, possibly hours
            # in, as "Filament is runout". Refuse to start instead, and say what to
            # change. Issue #131: T1 was left on its default gate 1, which was
            # empty, while the PLA it needed was loaded in gate 2.
            if used_tools:
                problems = [f"T{tool} uses gate {gate}, which {reason}"
                            for tool, gate, reason in unmapped_tools if tool in used_tools]
                problems += [f"T{tool} has no gate assigned"
                             for tool in used_tools if tool >= len(self.ace.tools)]
                if problems:
                    message = (
                        f"Not starting this print: {'; '.join(problems)}. Load filament into "
                        "that gate, or change which gate each tool uses with MMU_TTG_MAP "
                        f"(the current map is MAP={','.join(str(g) for g in self.ace.ttg_map)}), "
                        "then start the print again."
                    )
                    logging.error(f"patch_print_data: {message}")
                    raise self.server.error(message)
            elif unmapped_tools:
                logging.warning(
                    "patch_print_data: left out of the gate mapping because their gate is empty "
                    f"or missing: {', '.join(f'T{t}' for t, _, _ in unmapped_tools)}. "
                    f"{filename!r} has no referenced_tools trailer, so it is unknown whether "
                    "the print uses them."
                )

            if not mapping:
                logging.info("No ACE gate mapping available, skipping AMS settings injection")
                return print_data

            print_data["ams_settings"] = {
                "use_ams": True,
                "ams_box_mapping": mapping
            }

            logging.debug(f"mmu_ace: patch_print_data: {json.dumps(print_data)}")

            # Auto-feed filament when the ACE has no slot loaded into the toolhead
            # going into this print. Without this, prints fail to extrude after the
            # ACE retracts filament between prints (the touchscreen Color Match →
            # Print flow currently doesn't issue FEED_FILAMENT; this hook fills
            # that gap). See issue #464.
            #
            # Only when the file does not select a tool itself. A file with
            # T-commands (or MMU_CHANGE_TOOL) gets its filament loaded by gklib's
            # own tool-change handler at the first one, so feeding here as well
            # is redundant at best. On KS1 2.7.2.7 it is harmful: G9111 heats to
            # print temperature before LeviQ probing, the feed starts, probing
            # drops the nozzle target and gklib aborts the feed with "Extruder
            # must heat up first", failing the print (issue #196). Feeding a gate
            # the file does not start with also forces an unload and reload
            # (issue #20).
            #
            # That leaves the case this hook exists for: no tool command in the
            # file and a gate picked with touchscreen Color Match (#443). Without
            # a Color Match selection there is nothing to go on, so skip.
            if self.ace.loaded_gate == TOOL_GATE_UNKNOWN and mapping:
                candidate = None
                source = None

                if not getattr(self, "_auto_feed_enabled", True):
                    logging.info("patch_print_data: auto_feed is disabled in [mmu_ace], skipping auto-feed")
                elif used_tools:
                    logging.info(
                        f"patch_print_data: {filename!r} selects its own tools "
                        f"(T{', T'.join(str(t) for t in used_tools)}), the printer loads "
                        f"the filament at the first tool change; skipping auto-feed"
                    )
                elif self.ace.gate != TOOL_GATE_UNKNOWN:
                    candidate = self.ace.gate
                    source = "Color Match (self.ace.gate)"
                else:
                    logging.info(
                        f"patch_print_data: {filename!r} selects no tool and there is no "
                        f"Color Match selection; skipping auto-feed"
                    )

                if candidate is not None:
                    # Reject a target gate the printer doesn't have. A stale Color
                    # Match value or an out-of-range ttg_map entry would otherwise
                    # resolve to an ID/INDEX pair pointing at a non-existent ACE,
                    # and the resulting FEED_FILAMENT response from gklib is
                    # undefined.
                    num_gates = sum(len(unit.gates) for unit in self.ace.units)
                    if not isinstance(candidate, int) or not 0 <= candidate < num_gates:
                        logging.warning(
                            f"patch_print_data: target gate {candidate!r} (via {source}) "
                            f"out of range for {num_gates}-gate setup; skipping auto-feed"
                        )
                    else:
                        target_gate = candidate
                        logging.info(
                            f"patch_print_data: no filament currently loaded, "
                            f"scheduling auto-feed for gate {target_gate} (via {source})"
                        )
                        # Cancel a poller left over from an earlier print-start attempt
                        # (patch_print_data is re-entered on each kobra.py network retry)
                        # so only one auto-feed can ever fire for this print.
                        if self._auto_feed_task is not None and not self._auto_feed_task.done():
                            logging.info("patch_print_data: cancelling stale auto-feed task")
                            self._auto_feed_task.cancel()
                        self._auto_feed_task = self.ace_controller.eventloop.create_task(
                            self._auto_feed_at_print_start(target_gate)
                        )

        return print_data

    async def _auto_feed_at_print_start(self, gate: int) -> None:
        """Auto-feed filament from `gate` shortly after a print starts.

        Workaround for issue #464: the Color Match → Print flow doesn't issue
        FEED_FILAMENT, so a print after the ACE has retracted filament starts
        with an empty nozzle and fails to extrude.

        Waits until the extruder has been commanded to a real print temperature
        (target >= 190 C) and is within 10 C of target. This avoids triggering
        during the LeviQ3 probing routine, which oscillates target between
        170 C (extru_temp) and 140 C (extru_end_temp) -- feeding during that
        window would either be rejected by min_extrude_temp or ooze onto the
        probing nozzle.

        Aborts early if the print enters a terminal state (cancelled / error /
        complete / standby) so a user-cancelled print doesn't leave the poller
        spinning for the full MAX_WAIT_SECONDS. Cancellation by the
        patch_print_data retry-tracker raises asyncio.CancelledError, which is
        caught at the outer scope so the task ends with a clear log line
        rather than the asyncio default "Task was destroyed" warning.
        """
        FEED_TARGET_MIN = 190
        FEED_TEMP_MARGIN = 10
        MAX_WAIT_SECONDS = 600
        POLL_INTERVAL = 2.0

        try:
            start = time.time()
            while time.time() - start < MAX_WAIT_SECONDS:
                try:
                    # Bail if loaded externally (e.g. via MMU_LOAD or T-command)
                    if self.ace.loaded_gate != TOOL_GATE_UNKNOWN:
                        logging.info(
                            f"auto-feed: gate {self.ace.loaded_gate} loaded externally, "
                            f"skipping scheduled auto-feed"
                        )
                        return

                    result = await self.ace_controller.printer.query_objects({
                        "extruder": ["temperature", "target"],
                        "print_stats": ["state"],
                    })
                    if not isinstance(result, dict):
                        result = {}

                    # Bail if the print is no longer running. Covers user
                    # cancel, gklib error, completion, and unexpected fall back
                    # to standby before heat-up — without this the poller
                    # would keep waiting up to MAX_WAIT_SECONDS after a cancel.
                    print_stats = result.get("print_stats") or {}
                    state = str(print_stats.get("state", "") or "").lower()
                    if state in ACE_AUTO_FEED_DEAD_PRINT_STATES:
                        logging.info(
                            f"auto-feed: print state is '{state}', "
                            f"abandoning auto-feed for gate {gate}"
                        )
                        return

                    ext = result.get("extruder") or {}
                    temp = float(ext.get("temperature", 0) or 0)
                    target = float(ext.get("target", 0) or 0)

                    if target >= FEED_TARGET_MIN and temp >= (target - FEED_TEMP_MARGIN):
                        ace_id = gate // 4
                        local_index = gate % 4
                        gcode = (
                            f"FEED_FILAMENT ID={ace_id} INDEX={local_index} "
                            f"LENGTH={self._auto_feed_length} "
                            f"SPEED={self._auto_feed_speed}"
                        )
                        logging.info(f"auto-feed: sending {gcode}")
                        try:
                            await self.ace_controller.printer.send_gcode(gcode)
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            # One attempt only. Re-sending into a print that
                            # just rejected the feed can push filament at the
                            # wrong moment again (issue #196).
                            logging.warning(
                                f"auto-feed: {gcode} failed ({exc}); not retrying"
                            )
                            return

                        self._commit_loaded_gate(gate)
                        return

                except asyncio.CancelledError:
                    # Never swallow cancellation via the broad Exception
                    # catch below — propagate to the outer handler so the
                    # task ends promptly and is logged.
                    raise
                except Exception as exc:
                    logging.warning(f"auto-feed: poll error: {exc}")

                await asyncio.sleep(POLL_INTERVAL)

            logging.warning(
                f"auto-feed: gave up after {MAX_WAIT_SECONDS}s "
                f"(extruder target never reached {FEED_TARGET_MIN} C)"
            )
        except asyncio.CancelledError:
            # patch_print_data cancels stale pollers before spawning new
            # ones; shutdown lands here too. No cleanup needed: the loaded
            # state is only mutated by _commit_loaded_gate on the success
            # path, so cancellation can never leave split state behind.
            logging.info(f"auto-feed: cancelled before completing (gate {gate})")
            raise

    def _commit_loaded_gate(self, gate: int) -> None:
        """Atomically mark `gate` as the gate now loaded into the toolhead.

        Single-threaded asyncio guarantees no concurrent reader can see
        split state across these three assignments — but ONLY if no
        `await` is introduced between them. Keep the writes here, in a
        sync helper, so the invariant is visible and a future change
        cannot accidentally interleave an await between the fields.
        """
        self.ace.gate = gate
        self.ace.tool = gate
        self.ace.loaded_gate = gate

        # Scheduled after the three assignments above, never between them.
        # This path sets loaded_gate itself, so _sync_loaded_gate_from_current_filament
        # sees no change on the next poll and never fires - without this, a print
        # started by auto-feed keeps debiting whichever spool was active before.
        self.ace_controller._spawn(
            self.ace_controller._activate_spoolman_for_gate(gate)
        )

    def _combine(self, sourceA, sourceB):
        result = {}
        self._merge(sourceA, result)
        self._merge(sourceB, result)
        return result

    def _merge(self, source, destination):
        for key, value in source.items():
            if isinstance(value, dict):
                # get node or create one
                node = destination.setdefault(key, {})
                self._merge(value, node)
            else:
                destination[key] = value

        return destination

    async def _handle_start_drying(self, web_request):
        """Start ACE dryer (Anycubic N033 protocol)"""
        hub_id = web_request.get_int("id")  # 0 or 1
        fan_speed = web_request.get_int("fan_speed", 0)  # Fan speed, default 0
        duration = web_request.get_int("duration")  # minutes
        temp = web_request.get_int("temp")  # Temperature in °C (required)

        params = {
            "id": hub_id,
            "duration": duration,
            "temp": temp,
            "fan_speed": fan_speed
        }

        try:
            result = await self.ace_controller.printer.send_request(
                "filament_hub/start_drying",
                params
            )
            return {"result": "ok", "data": result}
        except Exception as e:
            logging.error(f"Failed to start dryer: {e}")
            raise self.server.error(f"Dryer start failed: {e}")

    async def _handle_stop_drying(self, web_request):
        """Stop ACE dryer"""
        hub_id = web_request.get_int("id")

        try:
            result = await self.ace_controller.printer.send_request(
                "filament_hub/stop_drying",
                {"id": hub_id}
            )
            return {"result": "ok"}
        except Exception as e:
            logging.error(f"Failed to stop dryer: {e}")
            raise self.server.error(f"Dryer stop failed: {e}")

    async def _handle_set_fan_speed(self, web_request):
        """Adjust ACE dryer fan speed during operation"""
        hub_id = web_request.get_int("id")
        fan_speed = web_request.get_int("fan_speed")  # RPM

        try:
            result = await self.ace_controller.printer.send_request(
                "filament_hub/set_fan_speed",
                {"id": hub_id, "fan_speed": fan_speed}
            )
            return {"result": "ok"}
        except Exception as e:
            logging.error(f"Failed to set fan speed: {e}")
            raise self.server.error(f"Fan speed change failed: {e}")

    async def _handle_mmu_request(self, web_request):
        return {
            "status": self.get_status()
        }

    async def _handle_get_spool_id(self):
        """Return active spool ID (currently selected gate's spool_id)"""
        if self.ace.gate >= 0 and self.ace.gate < len(self.ace.units[0].gates):
            return {"spool_id": self.ace.units[0].gates[self.ace.gate].spool_id}
        return {"spool_id": None}

    async def _handle_spoolman_proxy_ws(self, request_method: str, path: str, query: str = "", body=None, use_v2_response: bool = False):
        """Handle WebSocket spoolman proxy requests from Fluidd"""

        # Handle GET /v1/spools - return all ACE spools
        if request_method == "GET" and path == "/v1/spools":
            spools = []

            for unit in self.ace.units:
                for gate in unit.gates:
                    # Only include gates with RFID data
                    if gate.spool_id > 0 and gate.sku:
                        vendor_name, filament_name = self.ace_controller.spool_display(gate)

                        # Convert color from RGBA to hex
                        color_hex = None
                        if gate.color and len(gate.color) >= 3:
                            color_hex = '{:02X}{:02X}{:02X}'.format(gate.color[0], gate.color[1], gate.color[2])

                        spool = {
                            "id": gate.spool_id,
                            "registered": "2024-01-01T00:00:00Z",
                            "filament": {
                                "id": gate.spool_id,
                                "registered": "2024-01-01T00:00:00Z",
                                "density": 1.24,
                                "diameter": 1.75,
                                "name": filament_name or gate.material,
                                "vendor": {
                                    "id": 1,
                                    "registered": "2024-01-01T00:00:00Z",
                                    "name": vendor_name
                                } if vendor_name else None,
                                "material": gate.material or "Unknown",
                                "color_hex": color_hex,
                                "settings_extruder_temp": gate.temperature if gate.temperature > 0 else None
                            },
                            "archived": False
                        }
                        spools.append(spool)

            if use_v2_response:
                return {"response": spools, "error": None}
            return spools

        # Handle GET /v1/info - return spoolman info
        if request_method == "GET" and path == "/v1/info":
            info = {
                "version": "0.20.0",
                "debug_mode": False,
                "automatic_backups": False,
                "data_dir": "/data"
            }
            if use_v2_response:
                return {"response": info, "error": None}
            return info

        # For other paths, return empty response
        if use_v2_response:
            return {"response": None, "error": None}
        return None

    async def _handle_spoolman_proxy(self, web_request):
        """Emulate Spoolman proxy endpoint for Fluidd

        Fluidd calls /server/spoolman/proxy with path=/v1/spools to get all spools.
        We intercept this and return ACE RFID data in Spoolman format.
        """
        try:
            path = web_request.get_str("path")
        except:
            # If path not provided, return empty response
            return {"response": None, "error": None}

        # Handle GET /v1/spools - return all ACE spools
        if path == "/v1/spools":
            spools = []

            for unit in self.ace.units:
                for gate in unit.gates:
                    # Only include gates with RFID data
                    if gate.spool_id > 0 and gate.sku:
                        vendor_name, filament_name = self.ace_controller.spool_display(gate)

                        # Convert color from RGBA to hex
                        color_hex = None
                        if gate.color and len(gate.color) >= 3:
                            color_hex = '{:02X}{:02X}{:02X}'.format(gate.color[0], gate.color[1], gate.color[2])

                        spool = {
                            "id": gate.spool_id,
                            "registered": "2024-01-01T00:00:00Z",
                            "filament": {
                                "id": gate.spool_id,
                                "registered": "2024-01-01T00:00:00Z",
                                "density": 1.24,
                                "diameter": 1.75,
                                "name": filament_name or gate.material,
                                "vendor": {
                                    "id": 1,
                                    "registered": "2024-01-01T00:00:00Z",
                                    "name": vendor_name
                                } if vendor_name else None,
                                "material": gate.material or "Unknown",
                                "color_hex": color_hex,
                                "settings_extruder_temp": gate.temperature if gate.temperature > 0 else None
                            },
                            "archived": False
                        }
                        spools.append(spool)

            return {"response": spools, "error": None}

        # For other paths, return empty response
        return {"response": None, "error": None}

    async def _handle_spoolman_spool(self, web_request):
        """Emulate Spoolman API for Fluidd compatibility

        Fluidd reads vendor from Spoolman API, not from MMU status.
        This translates ACE RFID data into Spoolman format.
        """
        # Extract spool_id from URL path: /server/spoolman/spool_id/107
        try:
            request_path = web_request.get_endpoint()
            spool_id = int(request_path.split('/')[-1])
        except (ValueError, IndexError, AttributeError):
            raise self.server.error("Invalid spool_id in URL path")

        # Find gate with matching spool_id across all units
        gate = None
        for unit in self.ace.units:
            for g in unit.gates:
                if g.spool_id == spool_id:
                    gate = g
                    break
            if gate:
                break

        if not gate:
            raise self.server.error(f"Spool ID {spool_id} not found in ACE units")

        vendor_name, filament_name = self.ace_controller.spool_display(gate)

        # Convert color from RGBA to hex (remove alpha for Spoolman)
        color_hex = None
        if gate.color and len(gate.color) >= 3:
            color_hex = '{:02X}{:02X}{:02X}'.format(gate.color[0], gate.color[1], gate.color[2])

        # Return Spoolman-compatible structure
        return {
            "id": spool_id,
            "registered": "2024-01-01T00:00:00Z",
            "filament": {
                "id": spool_id,
                "registered": "2024-01-01T00:00:00Z",
                "density": 1.24,  # Standard PLA density
                "diameter": 1.75,
                "name": filament_name or gate.material,
                "vendor": {
                    "id": 1,
                    "registered": "2024-01-01T00:00:00Z",
                    "name": vendor_name
                } if vendor_name else None,
                "material": gate.material or "Unknown",
                "color_hex": color_hex,
                "settings_extruder_temp": gate.temperature if gate.temperature > 0 else None
            },
            "archived": False
        }

# Add support for anycubic slicer
    def setup_anycubic_slicer(self):
        logging.debug("setup_anycubic_slicer")
        from .file_manager import file_manager
        
        # Seperate the metadata script out to fix a `ImportError: attempted relative import with no known parent package` error
        current_dir = os.path.dirname(os.path.abspath(__file__))
        file_manager.METADATA_SCRIPT = os.path.join(current_dir, "mmu_ace_metadata.py")
        
        logging.debug(f"setup_anycubic_slicer METADATA_SCRIPT: {file_manager.METADATA_SCRIPT}")


def load_component(config):
    return MmuAcePatcher(config)
