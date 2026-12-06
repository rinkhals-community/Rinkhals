"""The printer's external spool, shown as the Happy Hare bypass gate.

With no ACE connected, GoKlipper reports the external spool in use
(filament_hub.ext_spool) and mmu_ace reports it as the bypass gate (-2). What
the bypass holds (Happy Hare 4.2's bypass_filament, published in
active_filament) comes from Spoolman's active spool, else from the printer's
own external spool setting. A Spoolman pick is also sent on to that setting
through gkapi (mmu_ace_gkapi.py).

Split out of mmu_ace.py: MmuAceController owns one MmuBypass and feeds it the
filament_hub updates; MmuAcePatcher answers the MMU commands that have nothing
to drive in this mode through MmuBypassCommands. This module has no Moonraker
imports; what it needs from the controller is passed in as callables.
"""
from __future__ import annotations

import json
import logging
import os
import string
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Coroutine, Optional

from .mmu_ace_gkapi import ExtSpoolInfo, ExtSpoolMaterial, GkapiRpcClient


# Settings and answers

# Answer to gate, tool-map and spool edits while the external spool is in use.
GATE_EDIT_HINT = "Gate and tool-map edits apply to the ACE; set the external spool in Spoolman."
# Answer to load and unload commands while the external spool is in use.
EXTRUDER_HINT = "Load and unload it at the extruder."

# Where the printer keeps the external spool's material and colour, as set on
# its screen: {"type": "PLA", "color": [r, g, b]}. Written by gkapi; read here
# only, since gkapi keeps its own copy in memory and never re-reads it.
EXT_FILAMENT_PATH = "/useremain/dev/ext_filament"


# Colour helpers: private copies of mmu_ace's, which this module cannot import
# (mmu_ace imports it).

def _rgb_to_hex(rgb: list[int]) -> str:
    """RRGGBBFF, as mmu_ace's rgba_to_hex(rgb_to_rgba(rgb))."""
    return "{:02X}{:02X}{:02X}FF".format(*rgb[:3])


def _hex_to_rgb(hex6: str) -> tuple[int, int, int]:
    """(r, g, b) from the first six hex digits, as mmu_ace's hex_to_rgb."""
    return (int(hex6[0:2], 16), int(hex6[2:4], 16), int(hex6[4:6], 16))


# Models

@dataclass(frozen=True)
class FilamentInfo:
    """A filament as Happy Hare 4.2's active_filament describes it: what the
    selected ACE gate holds, or the external spool (HH's bypass_filament)."""
    filament_name: str = ""
    material: str = ""
    vendor: str = ""
    color: str = ""  # RRGGBBAA, as the gate colours
    spool_id: int = -1
    temperature: int = -1

    @property
    def known(self) -> bool:
        """False for NO_FILAMENT, i.e. nothing is set."""
        return self != NO_FILAMENT

    @classmethod
    def from_ext_filament(cls, data: Any) -> "FilamentInfo":
        """The printer's own setting, {"type": "PLA", "color": [r, g, b]}."""
        if not isinstance(data, dict):
            return NO_FILAMENT
        material = str(data.get("type") or "").strip()
        rgb = data.get("color")
        color = ""
        if (isinstance(rgb, list) and len(rgb) >= 3
                and all(type(c) is int and 0 <= c <= 255 for c in rgb[:3])):
            color = _rgb_to_hex(rgb)
        return cls(filament_name=material, material=material, color=color)

    @classmethod
    def from_spool(cls, spool: dict[str, Any],
                   read_spoolman_info: Callable[[dict[str, Any]], dict[str, Any]],
                   filament_name: Callable[[str, str], str]) -> "FilamentInfo":
        """A Spoolman spool (its raw JSON) as the bypass filament.

        read_spoolman_info and filament_name are mmu_ace's own naming rules,
        so the bypass is named the same way as an ACE gate.
        """
        filament = spool.get("filament") or {}
        naming = read_spoolman_info(spool)
        vendor: str = naming["vendor"] or ""
        name: str = naming["name"] or ""
        material = str(filament.get("material") or "").strip()
        hexes = str(filament.get("color_hex") or filament.get("multi_color_hexes") or "")
        hex6 = hexes.split(",")[0].strip().lstrip("#").upper()[:6]
        if len(hex6) != 6 or any(c not in string.hexdigits for c in hex6):
            hex6 = ""
        spool_id = spool.get("id")
        temperature = filament.get("settings_extruder_temp")
        return cls(
            filament_name=filament_name(vendor, name) or material,
            material=material,
            vendor=vendor,
            color=f"{hex6}FF" if len(hex6) == 6 else "",
            spool_id=spool_id if isinstance(spool_id, int) else -1,
            temperature=temperature if isinstance(temperature, int) else -1,
        )


# Nothing known about the filament. Frozen, so it compares by value.
NO_FILAMENT = FilamentInfo()


@dataclass(frozen=True)
class SpoolSource:
    """Spoolman as the bypass sees it; provided by mmu_ace's controller.

    active_spool_id() is Spoolman's active spool (None: none, or no Spoolman).
    in_ace(spool_id) says whether an ACE gate is assigned that spool.
    fetch(spool_id) returns the spool as a FilamentInfo, named like an ACE
    gate; None when Spoolman has no such spool; raises when it cannot answer.
    """
    active_spool_id: Callable[[], Optional[int]]
    in_ace: Callable[[int], bool]
    fetch: Callable[[int], Awaitable[Optional[FilamentInfo]]]


# External spool state, owned by MmuAceController

class MmuBypass:
    """External spool mode and what the bypass holds.

    spools is Spoolman: the active spool, ACE assignments and spool details.
    spawn(coro) runs a background task; push_status() sends a full status update;
    reset_status_cache() makes the next push a full snapshot.
    sync_ext_spool sends Spoolman picks on to the printer's own setting (gkapi).
    """

    def __init__(
        self,
        spools: SpoolSource,
        spawn: Callable[[Coroutine[Any, Any, None]], Any],
        push_status: Callable[[], None],
        reset_status_cache: Callable[[], None],
        retry_s: float,
        sync_ext_spool: bool = False,
    ) -> None:
        self._spools = spools
        self._spawn = spawn
        self._push_status = push_status
        self._reset_status_cache = reset_status_cache
        # How long a failed or empty spool lookup is left alone.
        self._retry_s = retry_s

        # External spool mode: no ACE connected and GoKlipper reports the
        # external spool in use. mmu_ace reports it as the bypass gate.
        self.in_use: bool = False
        # filament_hub.filament_present: the toolhead filament sensor (an
        # encoder on KS1) sees filament. Only meaningful while in_use.
        self.filament_present: bool = False
        # Last filament_hub.ext_spool seen. Subscription updates only carry the
        # keys that changed, so this outlives the update that set it.
        self._hub_ext_spool: bool = False

        # What the bypass shows while the external spool is in use. The
        # Spoolman active spool wins; without one, the printer's own external
        # spool setting. See filament.
        self._spool_id: Optional[int] = None
        # An ACE gate's spool picked in Spoolman while in this mode: taken as
        # the roll having moved to the external holder, so it is the bypass.
        self._picked_ace_spool: Optional[int] = None
        self._spool_info: FilamentInfo = NO_FILAMENT
        self._ext_filament: FilamentInfo = NO_FILAMENT
        self._ext_filament_mtime: Optional[float] = None
        # The bypass spool being fetched, and when its last fetch failed.
        self._spool_fetching: Optional[int] = None
        self._spool_failed_at: Optional[float] = None
        # Sends a Spoolman pick for the bypass on to the printer's own external
        # spool setting (gkapi). None = off ([mmu_ace] external_spool_sync).
        self.gkapi: Optional[GkapiRpcClient] = GkapiRpcClient() if sync_ext_spool else None
        # The spool picked in Spoolman whose details are still on their way;
        # only a pick is sent on, so a value set on the screen since is kept.
        self._sync_pending: Optional[int] = None
        # The next setting to send, and whether a sender task is running.
        self._outbox: Optional[ExtSpoolInfo] = None
        self._sending: bool = False

    # Published state

    @property
    def filament(self) -> FilamentInfo:
        """What the bypass holds: the Spoolman pick, else the printer's setting."""
        if self._spool_id is not None and self._spool_info.known:
            return self._spool_info
        return self._ext_filament

    # External spool mode (filament_hub)

    def update(self, filament_hub: Any, ace_connected: bool) -> bool:
        """Track GoKlipper's external-spool fields from a filament_hub status.

        Decoded from gklib (KS1 2.7.3.5, FilamentHub.Get_status):
        ext_spool = no ACE connected and the current print is not an ACE print;
        filament_present = toolhead filament sensor. Checked on a KS1 with the
        ACE off: hand-loading filament sets filament_present 1, pulling it out 0.

        A connected ACE ends the mode, whatever ext_spool last said.

        Returns True when what get_status() reports changed, so the caller
        pushes an update.
        """
        if not isinstance(filament_hub, dict):
            return False

        if "ext_spool" in filament_hub:
            self._hub_ext_spool = bool(filament_hub["ext_spool"])
        present = self.filament_present
        if "filament_present" in filament_hub:
            present = bool(filament_hub["filament_present"])

        active = self._hub_ext_spool and not ace_connected
        mode_changed = active != self.in_use
        present_changed = present != self.filament_present

        self.in_use = active
        self.filament_present = present

        if not active:
            # The ACE has its gates back; the next mode starts from Spoolman's
            # active spool again, which is usually just the last ACE roll.
            self._picked_ace_spool = None
        if mode_changed:
            logging.info(f"[mmu_ace] External spool mode {'on' if active else 'off'}")
            # Same reason as in _disable_ace: the next push must be a full
            # snapshot, not a diff against the other mode.
            self._reset_status_cache()
        if active:
            # Refetched each time the mode turns on, so a rename or recolour in
            # Spoolman shows up; otherwise only retried after a failed fetch.
            self._refresh_spool(refetch=mode_changed)

        # A stat per hub update: the screen setting can change at any time and
        # nothing announces it.
        ext_changed = active and self._read_ext_filament()

        return mode_changed or (active and (present_changed or ext_changed))

    def _read_ext_filament(self) -> bool:
        """Re-read EXT_FILAMENT_PATH if it changed. True when what it says changed."""
        try:
            mtime: Optional[float] = os.stat(EXT_FILAMENT_PATH).st_mtime
        except OSError:
            mtime = None
        if mtime == self._ext_filament_mtime:
            return False
        self._ext_filament_mtime = mtime

        info = NO_FILAMENT
        if mtime is not None:
            try:
                with open(EXT_FILAMENT_PATH, "r") as f:
                    info = FilamentInfo.from_ext_filament(json.load(f))
            except (OSError, ValueError) as e:
                logging.debug(f"[mmu_ace] {EXT_FILAMENT_PATH} not readable: {e}")

        changed = info != self._ext_filament
        self._ext_filament = info
        return changed

    # Spoolman active spool

    def _refresh_spool(self, refetch: bool = False, picked: bool = False) -> None:
        """Follow Spoolman's active spool for the bypass, fetching its details.

        An ACE gate's spool is left out (loading a gate makes it the active
        spool, so with the ACE off it is usually the last ACE roll) unless it
        was picked while in this mode (picked=True, see on_active_spool_set).
        """
        spool_id = self._spools.active_spool_id()
        if not isinstance(spool_id, int) or spool_id <= 0:
            spool_id = None
        elif self._spools.in_ace(spool_id):
            if picked and spool_id != self._picked_ace_spool:
                logging.warning(f"[mmu_ace] Spool {spool_id} is assigned to an ACE gate but was "
                                "picked in Spoolman with no ACE connected: using it as the "
                                "external spool (the gate assignment is kept)")
                self._picked_ace_spool = spool_id
            if spool_id != self._picked_ace_spool:
                spool_id = None
        if spool_id != self._picked_ace_spool:
            self._picked_ace_spool = None

        if spool_id != self._spool_id:
            self._spool_id = spool_id
            self._spool_info = NO_FILAMENT
            self._spool_failed_at = None
            refetch = True
        if spool_id is None or self._spool_fetching == spool_id:
            return
        if not refetch:
            if self._spool_info.known:
                return
            failed_at = self._spool_failed_at
            if failed_at is not None and time.monotonic() - failed_at < self._retry_s:
                return
        self._spool_fetching = spool_id
        self._spawn(self._fetch_spool(spool_id))

    def on_active_spool_set(self, spool_id: Optional[int]) -> None:
        """spoolman:active_spool_set: a new pick for the bypass, if the mode is on.

        Spoolman's own spool_id is read again in _refresh_spool, so the
        argument only says that something changed.
        """
        if not self.in_use:
            return
        before = self.filament
        self._refresh_spool(picked=True)
        self._sync_pending = self._spool_id
        if self._spool_id is not None and self._spool_info.known:
            self._sync_ext_spool(self._spool_info)
        if self.filament != before:
            self._push_status()

    async def _fetch_spool(self, spool_id: int) -> None:
        """Background task: fetch the bypass spool from Spoolman, show it, and
        send it on to the printer if it was picked (see _sync_ext_spool)."""
        try:
            info = await self._spools.fetch(spool_id)
        except Exception as e:
            # Shown from the printer's own setting until Spoolman answers.
            logging.info(f"[mmu_ace] Bypass spool {spool_id}: details unavailable ({e})")
            if spool_id == self._spool_id:
                self._spool_failed_at = time.monotonic()
            return
        finally:
            if self._spool_fetching == spool_id:
                self._spool_fetching = None
        if spool_id != self._spool_id:
            return  # Picked something else meanwhile.
        if info is None:
            logging.info(f"[mmu_ace] Bypass spool {spool_id} not found in Spoolman")
            self._spool_failed_at = time.monotonic()
            return
        if info != self._spool_info:
            self._spool_info = info
            if self.in_use:
                self._push_status()
        self._sync_ext_spool(info)

    # Printer setting sync (gkapi)

    def _sync_ext_spool(self, bypass: FilamentInfo) -> None:
        """Send a picked bypass spool to the printer's external spool setting."""
        if self._sync_pending != bypass.spool_id:
            return
        self._sync_pending = None
        if self.gkapi is None:
            return
        material = ExtSpoolMaterial.parse(bypass.material)
        if material is None or len(bypass.color) < 6:
            logging.info(f"[mmu_ace] Spool {bypass.spool_id}: material {bypass.material!r} "
                         "or its colour has no match on the printer screen; "
                         "external spool setting left as it is")
            return
        info = ExtSpoolInfo(material=material, rgb=_hex_to_rgb(bypass.color[:6]))
        # The screen may have changed it since the last hub update re-read it.
        self._read_ext_filament()
        current = self._ext_filament
        # Skipped only when nothing is queued or in flight: an earlier pick
        # still to land would otherwise end up as the printer's setting.
        if (not self._sending and current.material == material.value
                and current.color[:6] == info.hex):
            return
        self._outbox = info
        if not self._sending:
            self._sending = True
            self._spawn(self._send_ext_spool())

    async def _send_ext_spool(self) -> None:
        """Background task (see spawn): nothing waits on it, a failure is only logged.

        One sender at a time, always sending the latest pick, so two quick
        picks cannot reach gkapi in the wrong order.
        """
        try:
            while self._outbox is not None:
                info, self._outbox = self._outbox, None
                gkapi = self.gkapi
                if gkapi is None:
                    return
                try:
                    await gkapi.set_ext_spool(info)
                    logging.info(f"[mmu_ace] Printer external spool set to {info.material.value} "
                                 f"#{info.hex} (screen shows it after a restart)")
                    # Now the printer's setting. gkapi may write the file
                    # later or not at all, and an idle printer sends no hub
                    # update to re-read it, so it is kept from here.
                    before = self.filament
                    self._ext_filament = FilamentInfo.from_ext_filament(info.to_params())
                    if self.in_use and self.filament != before:
                        self._push_status()
                except Exception as e:
                    logging.error(f"[mmu_ace] Could not set the printer's external spool: {e}")
        finally:
            self._sending = False


# G-code commands, used by MmuAcePatcher

# A G-code command's KEY=value arguments, and the call that forwards the
# command to GoKlipper unchanged (kobra.py gcode handlers).
GcodeArgs = dict[str, Optional[str]]
Delegate = Callable[[], Awaitable[Any]]


class MmuBypassCommands:
    """MMU commands in external spool mode, where there is no ACE to drive.

    in_use() says whether external spool mode is on (MmuBypass.in_use);
    respond(message) answers on the console.
    """

    def __init__(self, in_use: Callable[[], bool],
                 respond: Callable[[str], Awaitable[None]]) -> None:
        self._in_use = in_use
        self._respond = respond

    # Wiring

    def gcode_handlers(self) -> dict[str, Callable[[GcodeArgs, Delegate], Awaitable[Any]]]:
        """Commands that are not ACE commands, registered only to answer in this mode."""
        return {
            "MMU_PRELOAD": self.on_gcode_mmu_preload,
            "MMU_UNLOCK": self.on_gcode_mmu_unlock,
        }

    # Answers

    async def refuse(self, command: str, hint: str = EXTRUDER_HINT) -> bool:
        """In external spool mode there is no ACE to drive: answer instead of
        heating the nozzle or sending ACE commands to GoKlipper. Returns True
        when the command was answered and must stop here."""
        if not self._in_use():
            return False
        message = f"{command}: no ACE connected, the external spool is in use."
        if hint:
            message = f"{message} {hint}"
        logging.info(message)
        await self._respond(message)
        return True

    # G-code commands

    async def on_gcode_mmu_preload(self, args: GcodeArgs, delegate: Delegate) -> Any:
        """Not an ACE command; registered only to answer in external spool mode."""
        if await self.refuse("MMU_PRELOAD"):
            return None
        return await delegate()

    async def on_gcode_mmu_unlock(self, args: GcodeArgs, delegate: Delegate) -> Any:
        """Not an ACE command; registered only to answer in external spool mode."""
        if await self.refuse("MMU_UNLOCK"):
            return None
        return await delegate()
