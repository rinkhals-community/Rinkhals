"""gkapi's local RPC client: framing, reply matching, errors, and the screen's
material list.

mmu_ace_gkapi is pure (stdlib only), so it is loaded here by file path with no
Moonraker shims. The external spool sync that goes through it is tested in
test_mmu_bypass.py (MmuAceExternalSpoolSyncTests).
"""

import asyncio
import importlib.util
import json
import sys
import unittest
from pathlib import Path

MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "files/4-apps/home/rinkhals/apps/40-moonraker/mmu_ace_gkapi.py"
)


def load_gkapi_module():
    name = "mmu_ace_gkapi_under_test"
    spec = importlib.util.spec_from_file_location(name, MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    # dataclasses looks its module up while building the class.
    sys.modules[name] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


GKAPI = load_gkapi_module()


class GkapiRpcClientTests(unittest.IsolatedAsyncioTestCase):
    """Against a local socket speaking gkapi's framing: JSON + 0x03, replies
    matched by id, unrelated pushes on the same connection."""

    gkapi = GKAPI

    async def _serve(self, reply):
        self.received = []

        async def handle(reader, writer):
            raw = await reader.readuntil(b"\x03")
            request = json.loads(raw[:-1])
            self.received.append(request)
            for message in reply(request):
                writer.write(json.dumps(message).encode() + b"\x03")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        self.addAsyncCleanup(self._close, server)
        port = server.sockets[0].getsockname()[1]
        return self.gkapi.GkapiRpcClient(port=port, timeout=2.0)

    @staticmethod
    async def _close(server):
        server.close()
        await server.wait_closed()

    async def test_set_info_sends_the_screen_shape_and_skips_pushes(self):
        client = await self._serve(lambda req: [
            {"id": 0, "method": "process_status_update", "params": {}},
            {"id": req["id"], "result": {}},
        ])
        info = self.gkapi.ExtSpoolInfo(material=self.gkapi.ExtSpoolMaterial.PLA, rgb=(255, 0, 0))

        await client.set_ext_spool(info)

        self.assertEqual(self.received[0]["method"], "Filament/SetInfo")
        self.assertEqual(self.received[0]["params"], {"type": "PLA", "color": [255, 0, 0]})

    async def test_error_reply_raises(self):
        client = await self._serve(lambda req: [{"id": req["id"], "error": "bad"}])

        with self.assertRaises(self.gkapi.GkapiRpcError):
            await client.call(self.gkapi.GkapiRpcMethod.FILAMENT_GET_INFO, {})

    async def test_unreachable_raises(self):
        client = self.gkapi.GkapiRpcClient(port=1, timeout=1.0)

        with self.assertRaises(self.gkapi.GkapiRpcError):
            await client.call(self.gkapi.GkapiRpcMethod.FILAMENT_GET_INFO, {})

    def test_material_parse(self):
        parse = self.gkapi.ExtSpoolMaterial.parse
        self.assertIs(parse("petg-cf"), self.gkapi.ExtSpoolMaterial.PETG_CF)
        self.assertIs(parse(" TPU   95a "), self.gkapi.ExtSpoolMaterial.TPU_95A)
        self.assertIsNone(parse("PLA Rainbow"))
        self.assertIsNone(parse(""))

    async def test_garbage_and_other_ids_are_skipped(self):
        async def handle(reader, writer):
            raw = await reader.readuntil(b"\x03")
            request = json.loads(raw[:-1])
            writer.write(b"not json\x03")
            writer.write(json.dumps({"id": request["id"] + 1, "result": {"x": 1}}).encode() + b"\x03")
            writer.write(json.dumps({"id": request["id"], "result": {"type": "TPU"}}).encode() + b"\x03")
            await writer.drain()
            writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        self.addAsyncCleanup(self._close, server)
        client = self.gkapi.GkapiRpcClient(port=server.sockets[0].getsockname()[1], timeout=2.0)

        result = await client.call(self.gkapi.GkapiRpcMethod.FILAMENT_GET_INFO, {})

        self.assertEqual(result, {"type": "TPU"})

    async def test_a_missing_result_reads_as_empty(self):
        client = await self._serve(lambda req: [{"id": req["id"]}])

        result = await client.call(self.gkapi.GkapiRpcMethod.FILAMENT_SET_INFO, {})

        self.assertEqual(result, {})

    async def test_no_reply_times_out(self):
        async def handle(reader, writer):
            await reader.readuntil(b"\x03")
            await reader.read()  # Silent until the client gives up and hangs up.
            writer.close()

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        self.addAsyncCleanup(self._close, server)
        client = self.gkapi.GkapiRpcClient(port=server.sockets[0].getsockname()[1], timeout=0.2)

        with self.assertRaises(self.gkapi.GkapiRpcError):
            await client.call(self.gkapi.GkapiRpcMethod.FILAMENT_GET_INFO, {})

    async def test_closed_without_reply_raises(self):
        client = await self._serve(lambda req: [])

        with self.assertRaises(self.gkapi.GkapiRpcError):
            await client.call(self.gkapi.GkapiRpcMethod.FILAMENT_GET_INFO, {})

    async def test_each_call_gets_its_own_id(self):
        client = await self._serve(lambda req: [{"id": req["id"], "result": {}}])

        await client.call(self.gkapi.GkapiRpcMethod.FILAMENT_GET_INFO, {})
        first = self.received[0]["id"]
        await client.call(self.gkapi.GkapiRpcMethod.FILAMENT_GET_INFO, {})

        self.assertNotEqual(self.received[-1]["id"], first)


class ExtSpoolModelTests(unittest.TestCase):
    def test_to_params_is_the_screen_shape(self):
        info = GKAPI.ExtSpoolInfo(material=GKAPI.ExtSpoolMaterial.TPU_95A, rgb=(1, 2, 3))

        self.assertEqual(info.to_params(), {"type": "TPU 95A", "color": [1, 2, 3]})

    def test_every_member_parses_back_to_itself(self):
        for member in GKAPI.ExtSpoolMaterial:
            with self.subTest(member=member):
                self.assertIs(GKAPI.ExtSpoolMaterial.parse(member.value.lower()), member)

    def test_methods_are_the_wire_names(self):
        self.assertEqual(GKAPI.GkapiRpcMethod.FILAMENT_SET_INFO, "Filament/SetInfo")
        self.assertEqual(GKAPI.GkapiRpcMethod.FILAMENT_GET_INFO, "Filament/GetInfo")


class GkapiRpcDeadlineTests(unittest.IsolatedAsyncioTestCase):
    gkapi = GKAPI

    @staticmethod
    async def _close(server):
        server.close()
        await server.wait_closed()

    async def test_pushes_do_not_extend_the_timeout(self):
        # gkapi keeps pushing status updates; the missing reply must still time out.
        async def handle(reader, writer):
            await reader.readuntil(b"\x03")
            try:
                while True:
                    writer.write(json.dumps({"id": 0, "method": "process_status_update"}).encode() + b"\x03")
                    await writer.drain()
                    await asyncio.sleep(0.05)
            except (ConnectionError, OSError):
                pass

        server = await asyncio.start_server(handle, "127.0.0.1", 0)
        self.addAsyncCleanup(self._close, server)
        client = self.gkapi.GkapiRpcClient(port=server.sockets[0].getsockname()[1], timeout=0.3)

        with self.assertRaises(self.gkapi.GkapiRpcError):
            await asyncio.wait_for(client.call(self.gkapi.GkapiRpcMethod.FILAMENT_GET_INFO, {}), 2.0)

    def test_hex(self):
        info = GKAPI.ExtSpoolInfo(material=GKAPI.ExtSpoolMaterial.PLA, rgb=(150, 224, 5))
        self.assertEqual(info.hex, "96E005")
