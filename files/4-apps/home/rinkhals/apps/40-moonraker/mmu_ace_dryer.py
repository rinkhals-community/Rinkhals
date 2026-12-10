"""The ACE dryer, in one place.

Split out of mmu_ace.py: the dryer's status model, the heater_generic mmuN and
humidity objects Fluidd/Mainsail show, the dryer G-code commands (MMU_DRYER*,
SET_HEATER_TEMPERATURE for mmuN) and the /server/filament_hub/* endpoints.
MmuAcePatcher owns one MmuAceDryer and wires it into Moonraker; this module has
no Moonraker imports.
"""

import logging

from dataclasses import dataclass, asdict
from enum import StrEnum
from typing import Any, Awaitable, Callable, Optional


DEFAULT_DRYER_DURATION = 120  # minutes, when a start gives no DURATION
DEFAULT_DRYER_TEMP = 45  # °C (PLA); 55 for PETG, 65 for ABS


class MmuDryerState(StrEnum):
    """dryer_status.status values the ACE hub sends. Members are plain strings,
    so they compare equal to and serialize as the hub's own text."""
    STOP = "stop"
    DRYING = "drying"
    HEATER_ERR = "heater_err"

    @classmethod
    def parse(cls, raw) -> str:
        """The member for raw, or raw unchanged if the hub sent something new."""
        try:
            return cls(raw)
        except ValueError:
            return raw


@dataclass
class MmuDryerStatus:
    """The hub's dryer_status, in the units clients use."""
    status: str = MmuDryerState.STOP  # an MmuDryerState, or an unknown hub string as sent
    target_temp: int = 0
    duration: int = 0  # minutes the run was started with (0 when stopped)
    remaining: Optional[int] = None  # minutes, rounded up; None if the hub sent no remain_time

    @property
    def drying(self) -> bool:
        return self.status == MmuDryerState.DRYING


def dryer_status_from_unit(unit) -> MmuDryerStatus:
    """Map an ACE unit's dryer_status dict (GoKlipper filament_hubs[i]) to
    MmuDryerStatus. remain_time is in seconds; remaining is minutes, rounded up."""
    dryer = getattr(unit, "dryer", None) or {}
    remain_seconds = dryer.get("remain_time")
    return MmuDryerStatus(
        status=MmuDryerState.parse(dryer.get("status") or MmuDryerState.STOP),
        target_temp=dryer.get("target_temp", 0),
        duration=dryer.get("duration", 0),
        remaining=-(-int(remain_seconds) // 60) if remain_seconds is not None else None,
    )


@dataclass
class MmuDryerHeaterStatus:
    """heater_generic mmuN: the ACE dryer as a heater (Fluidd/Mainsail Power and Target)."""
    temperature: int
    index: int
    target: int
    power: int
    dryer_status: str
    dryer_duration: int  # minutes the run was started with (0 when stopped)
    dryer_remaining: int  # minutes


@dataclass
class MmuHumiditySensorStatus:
    """temperature_sensor mmuN_humidity: humidity shown as a sensor reading."""
    temperature: int
    index: int


class MmuAceDryer:
    """Dryer objects, commands and endpoints for every ACE unit.

    get_ace returns the current MmuAce (the patcher replaces it on reinit).
    send_request(method, params) sends a filament_hub/* request to GoKlipper.
    arg_int(name, args, default) reads an integer G-code argument.
    error(message) builds the exception an endpoint raises.
    refuse(command) answers a G-code command that can't run now (external
    spool in use) and returns True; by default nothing is refused.

    Settings come from [mmu_ace]: temperature_sensor (default true) and
    humidity_sensor (default false) pick the published objects; dryer_duration
    (minutes) is the run length when a start gives no DURATION.
    """

    def __init__(
        self,
        get_ace: Callable[[], Any],
        send_request: Callable[[str, dict], Awaitable[Any]],
        arg_int: Callable[..., int],
        error: Callable[[str], Exception] = RuntimeError,
        refuse: Optional[Callable[[str], Awaitable[bool]]] = None,
        temperature_sensor: bool = True,
        humidity_sensor: bool = False,
        dryer_duration: int = DEFAULT_DRYER_DURATION,
    ):
        self._get_ace = get_ace
        self._send_request = send_request
        self._arg_int = arg_int
        self._error = error
        self._refuse = refuse
        self.temperature_sensors_enabled = temperature_sensor
        self.humidity_sensors_enabled = humidity_sensor
        self.dryer_duration = dryer_duration

    # Wiring

    def gcode_handlers(self) -> dict:
        return {
            "MMU_DRYER_START": self.on_gcode_dryer_start,
            "MMU_DRYER": self.on_gcode_mmu_dryer,
            "MMU_DRYER_DURATION": self.on_gcode_mmu_dryer_duration,
            "SET_HEATER_TEMPERATURE": self.on_gcode_set_heater_temperature,
            "MMU_DRYER_STOP": self.on_gcode_dryer_stop,
            "MMU_DRYER_FAN_SPEED": self.on_gcode_dryer_fan_speed,
        }

    def endpoints(self) -> list:
        """(path, methods, handler) for each dryer HTTP endpoint."""
        return [
            ("/server/filament_hub/start_drying", ['POST'], self.handle_start_drying),
            ("/server/filament_hub/stop_drying", ['POST'], self.handle_stop_drying),
            ("/server/filament_hub/set_fan_speed", ['POST'], self.handle_set_fan_speed),
        ]

    # ACE units

    def _unit_ids(self) -> list:
        """Hub ids of the connected ACE units (GoKlipper filament_hubs[i].id).
        mmuN, UNIT=N and the id sent to the hub are all this number."""
        units = getattr(self._get_ace(), "units", None) or []
        return [getattr(unit, "id", index) for index, unit in enumerate(units)]

    async def _refused(self, command: str) -> bool:
        return self._refuse is not None and await self._refuse(command)

    def _is_connected(self, command: str, unit: int) -> bool:
        """True if an ACE with hub id `unit` is connected; warns otherwise."""
        ids = self._unit_ids()
        if unit in ids:
            return True
        logging.warning(
            f"{command} UNIT={unit}: no such ACE (connected: {ids or 'none'}, UNIT is the 0-based hub id)")
        return False

    # Published objects

    def heater_objects(self) -> dict:
        """Klipper-style objects, one set per ACE unit, named by its 0-based hub
        id (mmu0, mmu1, ...), so Fluidd and Mainsail list each ACE in their
        temperature panels and can graph it: heater_generic mmuN (temperature,
        dryer target and on/off, plus index and dryer time), and
        temperature_sensor mmuN_humidity when humidity is enabled."""
        ace = self._get_ace()
        if ace is None or not getattr(ace, "enabled", True) or not getattr(ace, "units", None):
            return {}
        objects = {}
        for position, unit in enumerate(ace.units):
            temp = getattr(unit, "temp", None)
            if temp is None:
                continue
            index = getattr(unit, "id", position)
            name = f"mmu{index}"
            if self.temperature_sensors_enabled:
                dryer = dryer_status_from_unit(unit)
                objects[f"heater_generic {name}"] = asdict(MmuDryerHeaterStatus(
                    temperature=temp,
                    index=index,
                    target=dryer.target_temp if dryer.drying else 0,
                    power=1 if dryer.drying else 0,
                    dryer_status=dryer.status,
                    dryer_duration=dryer.duration,
                    dryer_remaining=dryer.remaining or 0,
                ))
            humidity = getattr(unit, "humidity", None)
            if self.humidity_sensors_enabled and humidity is not None:
                objects[f"temperature_sensor {name}_humidity"] = asdict(
                    MmuHumiditySensorStatus(temperature=humidity, index=index))
        return objects

    def sensor_names(self) -> list:
        """Object names heater_objects() publishes. They go into the heaters
        lists, and kobra.py lists the names a patcher added there in
        objects/list."""
        return list(self.heater_objects())

    def add_to_heaters(self, status, is_subscription_update=False, requested=None):
        """Status patcher: put the ACE objects in heaters.available_sensors, and
        the heaters in available_heaters.

        Moonraker's temperature store (data_store) reads that list at klippy_ready
        and records only the sensors it names, so without this the ACE never gets
        a line on the Fluidd/Mainsail temperature graph.
        """
        heaters = status.get("heaters")
        if not isinstance(heaters, dict) or not isinstance(heaters.get("available_sensors"), list):
            return status
        sensors = list(heaters["available_sensors"])
        names = self.sensor_names()
        for name in names:
            if name not in sensors:
                sensors.append(name)
        updated = {**heaters, "available_sensors": sensors}
        heater_names = [n for n in names if n.startswith("heater_generic ")]
        if isinstance(heaters.get("available_heaters"), list):
            heaters_list = list(heaters["available_heaters"])
            for name in heater_names:
                if name not in heaters_list:
                    heaters_list.append(name)
            updated["available_heaters"] = heaters_list
        status["heaters"] = updated
        return status

    # G-code commands

    async def on_gcode_mmu_dryer(self, args: dict[str, str | None], delegate):
        """MMU_DRYER [UNIT=0] [DURATION=<minutes>] [TEMP=<celsius>]

        Handled here so it works from the UI macro buttons: those are sent
        through Moonraker. A Klipper macro of the same name only exists so
        Fluidd and Mainsail list the parameters; GoKlipper cannot run
        MMU_DRYER_START from inside a macro because it does not know it.
        """
        unit = self._arg_int("UNIT", args, default=0)
        duration = self._arg_int("DURATION", args, default=self.dryer_duration)
        temp = self._arg_int("TEMP", args, default=DEFAULT_DRYER_TEMP)
        if duration <= 0 or temp <= 0:
            logging.warning(f"MMU_DRYER needs DURATION and TEMP above 0 (got {duration}, {temp})")
            return None
        await self.on_gcode_dryer_start(
            {"UNIT": str(unit), "DURATION": str(duration), "TEMP": str(temp)}, delegate)
        return None

    async def on_gcode_mmu_dryer_duration(self, args: dict[str, str | None], delegate):
        """Set the dryer run length (minutes) for later starts:
        MMU_DRYER_DURATION DURATION=90. Used when a start gives no DURATION."""
        duration = self._arg_int("DURATION", args, default=0)
        if duration <= 0:
            logging.warning("MMU_DRYER_DURATION needs DURATION=<minutes> above 0")
            return None
        self.dryer_duration = duration
        logging.info(f"Dryer duration set to {duration} minutes")
        return None

    async def on_gcode_set_heater_temperature(self, args: dict[str, str | None], delegate):
        """SET_HEATER_TEMPERATURE HEATER="heater_generic mmuN" TARGET=n: a target
        above 0 starts the dryer on that unit at that temperature for the
        configured run length (dryer_duration, MMU_DRYER_DURATION), 0 stops it.
        Other heaters go to Klipper."""
        heater = str(args.get("HEATER") or "").strip()
        # Fluidd sends the short name (mmu0); accept the full object name too.
        if heater.startswith("heater_generic "):
            heater = heater[len("heater_generic "):]
        if not heater.startswith("mmu") or not heater[len("mmu"):].isdigit():
            return await delegate()
        unit = heater[len("mmu"):]
        target = self._arg_int("TARGET", args, default=0)
        if target > 0:
            await self.on_gcode_dryer_start(
                {"UNIT": unit, "DURATION": str(self.dryer_duration),
                 "TEMP": str(target)}, delegate)
        else:
            await self.on_gcode_dryer_stop({"UNIT": unit}, delegate)
        return None

    async def on_gcode_dryer_start(self, args: dict[str, str | None], delegate):
        """Start dryer: MMU_DRYER_START UNIT=0 [DURATION=<dryer_duration>] [TEMP=45] [FAN_SPEED=0]

        TEMP is optional and defaults to 45°C (suitable for PLA).
        Use 55°C for PETG, 65°C for ABS.
        """
        if await self._refused("MMU_DRYER_START"):
            return None
        unit = self._arg_int("UNIT", args, default=0)
        duration = self._arg_int("DURATION", args, default=self.dryer_duration)  # minutes
        temp = self._arg_int("TEMP", args, default=DEFAULT_DRYER_TEMP)
        fan_speed = self._arg_int("FAN_SPEED", args, default=0)
        if not self._is_connected("MMU_DRYER_START", unit):
            return

        params = {
            "id": unit,
            "duration": duration,
            "temp": temp,
            "fan_speed": fan_speed
        }

        try:
            await self._send_request("filament_hub/start_drying", params)
            logging.info(f"Started dryer on unit {unit} for {duration} minutes")
        except Exception as e:
            logging.error(f"Dryer start failed: {e}")

    async def on_gcode_dryer_stop(self, args: dict[str, str | None], delegate):
        """Stop dryer: MMU_DRYER_STOP UNIT=0"""
        if await self._refused("MMU_DRYER_STOP"):
            return None
        unit = self._arg_int("UNIT", args, default=0)
        if not self._is_connected("MMU_DRYER_STOP", unit):
            return

        try:
            await self._send_request("filament_hub/stop_drying", {"id": unit})
            logging.info(f"Stopped dryer on unit {unit}")
        except Exception as e:
            logging.error(f"Dryer stop failed: {e}")

    async def on_gcode_dryer_fan_speed(self, args: dict[str, str | None], delegate):
        """Adjust fan: MMU_DRYER_FAN_SPEED UNIT=0 SPEED=4000"""
        if await self._refused("MMU_DRYER_FAN_SPEED"):
            return None
        unit = self._arg_int("UNIT", args, default=0)
        speed = self._arg_int("SPEED", args)
        if not self._is_connected("MMU_DRYER_FAN_SPEED", unit):
            return

        try:
            await self._send_request(
                "filament_hub/set_fan_speed", {"id": unit, "fan_speed": speed})
            logging.info(f"Set dryer fan speed to {speed} RPM on unit {unit}")
        except Exception as e:
            logging.error(f"Fan speed change failed: {e}")

    # HTTP endpoints

    async def handle_start_drying(self, web_request):
        """Start ACE dryer (Anycubic N033 protocol)"""
        params = {
            "id": web_request.get_int("id"),  # 0 or 1
            "duration": web_request.get_int("duration", self.dryer_duration),  # minutes
            "temp": web_request.get_int("temp"),  # °C (required)
            "fan_speed": web_request.get_int("fan_speed", 0),
        }

        try:
            result = await self._send_request("filament_hub/start_drying", params)
            return {"result": "ok", "data": result}
        except Exception as e:
            logging.error(f"Failed to start dryer: {e}")
            raise self._error(f"Dryer start failed: {e}")

    async def handle_stop_drying(self, web_request):
        """Stop ACE dryer"""
        hub_id = web_request.get_int("id")

        try:
            await self._send_request("filament_hub/stop_drying", {"id": hub_id})
            return {"result": "ok"}
        except Exception as e:
            logging.error(f"Failed to stop dryer: {e}")
            raise self._error(f"Dryer stop failed: {e}")

    async def handle_set_fan_speed(self, web_request):
        """Adjust ACE dryer fan speed during operation"""
        hub_id = web_request.get_int("id")
        fan_speed = web_request.get_int("fan_speed")  # RPM

        try:
            await self._send_request(
                "filament_hub/set_fan_speed", {"id": hub_id, "fan_speed": fan_speed})
            return {"result": "ok"}
        except Exception as e:
            logging.error(f"Failed to set fan speed: {e}")
            raise self._error(f"Fan speed change failed: {e}")
