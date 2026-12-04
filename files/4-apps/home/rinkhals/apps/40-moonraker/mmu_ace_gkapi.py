"""Client for gkapi's local RPC, the channel the stock touchscreen uses.

gkapi (Anycubic's printer API process) listens on 127.0.0.1:18086 for JSON
messages terminated by 0x03, the same framing as Klipper's API socket. The
touchscreen (K3SysUi) sends Filament/SetInfo when the external spool is set on
it, and gkapi saves that to /useremain/dev/ext_filament. Checked on a KS1 with
firmware 2.7.3.5.

gkapi also pushes unrelated messages (process_status_update) on the same
connection, so a reply is matched by its id.

The running touchscreen reads the external spool only at boot: a SetInfo from
here reaches gkapi, the file, the slicer and the print checks at once, and the
screen after the next power cycle.

Split out of mmu_ace.py because it is self-contained.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Optional

GKAPI_RPC_HOST = "127.0.0.1"
GKAPI_RPC_PORT = 18086
GKAPI_RPC_TERMINATOR = b"\x03"
GKAPI_RPC_TIMEOUT_S = 3.0


class GkapiRpcMethod(StrEnum):
    FILAMENT_GET_INFO = "Filament/GetInfo"
    FILAMENT_SET_INFO = "Filament/SetInfo"


class ExtSpoolMaterial(StrEnum):
    """The external spool materials the stock touchscreen offers.

    Read from K3SysUi's material tables (KS1 2.7.3.5). Anything else is not
    sent: the screen has no entry to show it with.
    """
    PLA = "PLA"
    PLA_PLUS = "PLA+"
    PLA_SILK = "PLA Silk"
    PLA_MATTE = "PLA Matte"
    PLA_METAL = "PLA Metal"
    PLA_MARBLE = "PLA Marble"
    PLA_GLOW = "PLA Glow"
    PLA_GALAXY = "PLA Galaxy"
    PLA_CF = "PLA-CF"
    PETG = "PETG"
    PETG_CF = "PETG-CF"
    ABS = "ABS"
    ASA = "ASA"
    TPU = "TPU"
    TPU_95A = "TPU 95A"
    PVA = "PVA"
    PA = "PA"
    PC = "PC"

    @classmethod
    def parse(cls, value: str) -> Optional["ExtSpoolMaterial"]:
        """The member a material name means, ignoring case and spacing, or None."""
        wanted = " ".join(str(value or "").split()).casefold()
        for member in cls:
            if member.value.casefold() == wanted:
                return member
        return None


@dataclass(frozen=True)
class ExtSpoolInfo:
    """gkapi's external spool setting: Filament/GetInfo's result, SetInfo's params."""
    material: ExtSpoolMaterial
    rgb: tuple[int, int, int]

    def to_params(self) -> dict[str, Any]:
        return {"type": self.material.value, "color": list(self.rgb)}

    @property
    def hex(self) -> str:
        return "{:02X}{:02X}{:02X}".format(*self.rgb)


class GkapiRpcError(Exception):
    pass


class GkapiRpcClient:
    def __init__(self, host: str = GKAPI_RPC_HOST, port: int = GKAPI_RPC_PORT,
                 timeout: float = GKAPI_RPC_TIMEOUT_S):
        self.host = host
        self.port = port
        self.timeout = timeout
        # Clear of the ids K3SysUi uses for its own calls.
        self._ids = itertools.count(0x6D6D0000)

    async def call(self, method: GkapiRpcMethod, params: dict[str, Any]) -> dict[str, Any]:
        """One request on a fresh connection; the result, or GkapiRpcError.

        The timeout covers the whole call: gkapi pushes status updates on the
        same connection every few hundred ms, so a per-read timeout would never
        fire for a reply that does not come.
        """
        request_id = next(self._ids)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.host, self.port), self.timeout)
        except (OSError, asyncio.TimeoutError) as e:
            raise GkapiRpcError(f"gkapi not reachable on {self.host}:{self.port}: {e}") from e
        try:
            payload = json.dumps({"id": request_id, "method": method.value, "params": params})
            writer.write(payload.encode() + GKAPI_RPC_TERMINATOR)
            await writer.drain()
            while True:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise asyncio.TimeoutError(f"no reply within {self.timeout}s")
                raw = await asyncio.wait_for(reader.readuntil(GKAPI_RPC_TERMINATOR), remaining)
                try:
                    message = json.loads(raw[:-1])
                except ValueError:
                    continue
                if not isinstance(message, dict) or message.get("id") != request_id:
                    continue  # A status push or someone else's reply.
                if "error" in message:
                    raise GkapiRpcError(f"{method.value}: {message['error']}")
                result = message.get("result")
                return result if isinstance(result, dict) else {}
        except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError) as e:
            raise GkapiRpcError(f"{method.value}: {e}") from e
        finally:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception as e:
                logging.debug(f"[mmu_ace] gkapi connection close: {e}")

    async def set_ext_spool(self, info: ExtSpoolInfo) -> None:
        await self.call(GkapiRpcMethod.FILAMENT_SET_INFO, info.to_params())
