"""Shared fakes and the module loader for the mmu_ace test files."""

import functools
import importlib.util
import re
import sys
import types
import urllib.parse
from pathlib import Path
from typing import Any, Optional, Sequence


MODULE_PATH = (
    Path(__file__).resolve().parents[1]
    / "files/4-apps/home/rinkhals/apps/40-moonraker/mmu_ace.py"
)
MODULE_NAME = "testsupport.moonraker.components.mmu_ace"
# mmu_ace imports these as package siblings, so they must exist under those
# names before mmu_ace itself is executed.
SIBLING_MODULES = ("mmu_ace_tool_map", "mmu_ace_spool_store", "mmu_ace_sku", "mmu_ace_spoolman_client", "mmu_ace_spool_matcher", "mmu_ace_dryer")
COMMON_NAME = "testsupport.moonraker.common"
SIBLING_MODULES += ("mmu_bypass",)


class DummyTask:
    def __init__(self, coro):
        self._coro = coro
        coro.close()

    def cancel(self):
        return None

    def done(self):
        return True

    def add_done_callback(self, cb):
        cb(self)


class DummyEventLoop:
    def __init__(self):
        # delay_callback timers as (delay, callback); recorded, never fired.
        self.timers = []

    def create_task(self, coro):
        return DummyTask(coro)

    def delay_callback(self, delay, callback, *args):
        self.timers.append((delay, functools.partial(callback, *args)))


class DummyKlippyApis:
    async def query_objects(self, *args, **kwargs):
        return {}


class DummyKlippyConnection:
    async def request(self, *args, **kwargs):
        return {}


class DummyFuture:
    """Awaitable stand-in for the Future Moonraker's database methods return.

    Safe to drop un-awaited: mmu_ace awaits get_item() but deliberately does not
    await insert_item(), and a bare coroutine would raise "never awaited" warnings.
    """

    def __init__(self, result=None):
        self._result = result

    def __await__(self):
        yield from ()
        return self._result


class DummyDatabase:
    """Minimal stand-in for Moonraker's database component.

    Mirrors the parts mmu_ace uses, including register_local_namespace() raising
    on a repeat registration - that is real Moonraker behaviour and the reason the
    call must not sit anywhere reinit() can reach.
    """

    def __init__(self):
        self.namespaces: dict = {}
        self.registered: list = []

    def register_local_namespace(self, namespace, forbidden=False, parse_keys=False):
        if namespace in self.registered:
            raise RuntimeError(f"Namespace '{namespace}' already registered")
        self.registered.append(namespace)
        self.namespaces.setdefault(namespace, {})
        return None

    def insert_item(self, namespace, key, value):
        self.namespaces.setdefault(namespace, {})[key] = value
        return DummyFuture(None)

    def get_item(self, namespace, key=None, default=None):
        entries = self.namespaces.get(namespace, {})
        if key is None:
            return DummyFuture(dict(entries))
        return DummyFuture(entries.get(key, default))

    def delete_item(self, namespace, key):
        self.namespaces.get(namespace, {}).pop(key, None)
        return DummyFuture(None)


class DummyHttpResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def has_error(self):
        return self.status_code >= 400

    def json(self):
        return self._payload


class DummyHttpClient:
    """Stands in for Moonraker's http_client, serving a fake Spoolman.

    Filter behaviour is copied from a real Spoolman 0.22 instance rather than
    guessed: filament.material, filament.id and article_number narrow the result,
    limit/offset page it, and an unrecognised filter - filament.color_hex being
    the one that matters here - is **silently ignored and the full list comes
    back with HTTP 200**. That last part is why the matcher has to re-check every
    field client-side, so the fake has to reproduce it.
    """

    IGNORED_FILTERS = ("filament.color_hex", "color_hex")

    def __init__(self):
        self.spools: list = []
        self.requested: list = []
        self.fail = False
        # Status served for GET /v1/spool/<id> in place of the spool, if set.
        self.spool_status = None

    # --- inventory -----------------------------------------------------------

    def set_spools(self, spools):
        self.spools = spools

    # --- the fake server -----------------------------------------------------

    @staticmethod
    def _page(rows, params):
        offset = int(params.get("offset", 0))
        rows = rows[offset:]
        if "limit" in params:
            rows = rows[: int(params["limit"])]
        return rows

    @staticmethod
    def _colour_close(a, b, threshold):
        a, b = (a or "").strip().upper()[:6], (b or "").strip().upper()[:6]
        if len(a) < 6 or len(b) < 6:
            return False
        if threshold <= 0:
            return a == b
        try:
            dist = sum(abs(int(a[i:i + 2], 16) - int(b[i:i + 2], 16)) for i in (0, 2, 4))
        except ValueError:
            return False
        return dist / (255 * 3) * 100 <= threshold

    def _filaments(self):
        seen, out = set(), []
        for spool in self.spools:
            f = spool.get("filament") or {}
            if f.get("id") not in seen:
                seen.add(f.get("id"))
                out.append(f)
        return out

    async def get(self, url, **kwargs):
        self.requested.append(url)
        if self.fail:
            raise RuntimeError("spoolman unreachable")

        path, _, query = url.partition("?")
        params = dict(urllib.parse.parse_qsl(query))

        if path.endswith("/v1/filament"):
            rows = self._filaments()
            wanted = params.get("article_number")
            if wanted is not None:
                # Partial and case-insensitive, like the real thing.
                rows = [f for f in rows
                        if wanted.upper() in (f.get("article_number") or "").upper()]
            material = params.get("material")
            if material is not None:
                rows = [f for f in rows
                        if material.upper() in (f.get("material") or "").upper()]
            colour = params.get("color_hex")
            if colour is not None:
                # The real API defaults to a FUZZY threshold (~20); only an
                # explicit 0 means exact. Reproduced so a missing threshold shows
                # up as extra candidates here too, not just on real hardware.
                threshold = float(params.get("color_similarity_threshold", 20))
                rows = [f for f in rows
                        if self._colour_close((f.get("color_hex") or ""), colour, threshold)]
            return DummyHttpResponse(self._page(rows, params))

        if path.endswith("/v1/health"):
            return DummyHttpResponse({"status": "healthy"})

        by_id = re.search(r"/v1/spool/(\d+)$", path)
        if by_id is not None:
            # The by-ID route answers a dict, and 404 for a spool that is not there
            # (archived ones are still served, as on the real thing).
            if self.spool_status is not None:
                return DummyHttpResponse({}, self.spool_status)
            for spool in self.spools:
                if spool.get("id") == int(by_id.group(1)):
                    return DummyHttpResponse(spool)
            return DummyHttpResponse({"message": "No spool"}, 404)

        rows = list(self.spools)
        material = params.get("filament.material")
        if material is not None:
            # Case-insensitive, verified against a real Spoolman: PETG, petg and
            # PeTg all return the same 13 rows.
            rows = [s for s in rows
                    if ((s.get("filament") or {}).get("material") or "").upper()
                    == material.upper()]
        filament_id = params.get("filament.id")
        if filament_id is not None:
            wanted = {x.strip() for x in str(filament_id).split(",")}
            rows = [s for s in rows
                    if str((s.get("filament") or {}).get("id")) in wanted]
        if params.get("allow_archived", "false").lower() != "true":
            rows = [s for s in rows if not s.get("archived")]
        # Anything in IGNORED_FILTERS is deliberately not applied.
        return DummyHttpResponse(self._page(rows, params))

    # --- assertions ----------------------------------------------------------

    def unfiltered_spool_requests(self):
        """Requests that would pull the whole inventory in one response."""
        out = []
        for url in self.requested:
            path, _, query = url.partition("?")
            if not path.endswith("/v1/spool"):
                continue
            params = dict(urllib.parse.parse_qsl(query))
            if not any(k in params for k in ("filament.material", "filament.id")):
                out.append(url)
        return out


class DummySpoolman:
    """Records which spool IDs reach Moonraker's spoolman component.

    set_active_spool is synchronous at the pinned Moonraker commit; mmu_ace guards
    with inspect.isawaitable, so tests cover both shapes. spoolman_url and
    http_client mirror the real component, which is how spools are looked up.
    """

    def __init__(self, awaitable=False):
        self.activated: list = []
        self._awaitable = awaitable
        self.spoolman_url = "http://spoolman.test/api"
        self.http_client = DummyHttpClient()

    def set_active_spool(self, spool_id):
        self.activated.append(spool_id)
        # As Moonraker's component: the active spool is what was last set.
        self.spool_id = spool_id
        return DummyFuture(None) if self._awaitable else None

    def set_catalogue(self, *spools):
        """spools: (id, material, color_hex, last_used[, article_number]) tuples.

        The filament id defaults to the spool id, which is enough to tell
        filaments apart; pass spools sharing one filament explicitly if needed.
        """
        payload = []
        for entry in spools:
            i, mat, col, lu = entry[:4]
            article = entry[4] if len(entry) > 4 else None
            payload.append({
                "id": i, "last_used": lu,
                "filament": {"id": i, "material": mat, "color_hex": col,
                             "article_number": article, "name": f"spool {i}"},
            })
        self.http_client.set_spools(payload)

    def set_details(self, spool_id, name=None, vendor=None, color_hex=None):
        """Give one catalogue spool the descriptive fields Spoolman holds for it."""
        for spool in self.http_client.spools:
            if spool["id"] != spool_id:
                continue
            filament = spool["filament"]
            filament["name"] = name
            filament["vendor"] = {"id": 1, "name": vendor} if vendor else None
            if color_hex is not None:
                filament["color_hex"] = color_hex


_MISSING = object()


class DummyServer:
    error = RuntimeError

    def __init__(self):
        self.events = []
        self._eventloop = DummyEventLoop()
        self.database = DummyDatabase()
        self._components = {
            "klippy_apis": DummyKlippyApis(),
            "klippy_connection": DummyKlippyConnection(),
            "database": self.database,
        }

    def get_event_loop(self):
        return self._eventloop

    def lookup_component(self, name, default=_MISSING):
        """Matches Moonraker: raise when absent unless a default is supplied."""
        if name in self._components:
            return self._components[name]
        if default is _MISSING:
            raise KeyError(name)
        return default

    def add_spoolman(self, awaitable=False) -> "DummySpoolman":
        spoolman = DummySpoolman(awaitable=awaitable)
        self._components["spoolman"] = spoolman
        return spoolman

    def send_event(self, name, payload):
        self.events.append((name, payload))


def _ensure_package(name: str):
    if name not in sys.modules:
        package = types.ModuleType(name)
        # A real search path, so a sibling missing from SIBLING_MODULES (or one
        # imported by a sibling) still resolves instead of raising ImportError.
        package.__path__ = [str(MODULE_PATH.parent)] if name.endswith(".components") else []
        sys.modules[name] = package
    return sys.modules[name]


def load_mmu_ace_module():
    if MODULE_NAME in sys.modules:
        return sys.modules[MODULE_NAME]

    _ensure_package("testsupport")
    _ensure_package("testsupport.moonraker")
    _ensure_package("testsupport.moonraker.components")

    common_module = types.ModuleType(COMMON_NAME)
    common_module.WebRequest = type("WebRequest", (), {})
    common_module.APITransport = type("APITransport", (), {})
    common_module.RequestType = type("RequestType", (), {})
    sys.modules[COMMON_NAME] = common_module

    for sibling in SIBLING_MODULES:
        name = f"testsupport.moonraker.components.{sibling}"
        sib_spec = importlib.util.spec_from_file_location(
            name, MODULE_PATH.parent / f"{sibling}.py")
        sib_module = importlib.util.module_from_spec(sib_spec)
        sys.modules[name] = sib_module
        assert sib_spec.loader is not None
        sib_spec.loader.exec_module(sib_module)

    spec = importlib.util.spec_from_file_location(MODULE_NAME, MODULE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[MODULE_NAME] = module
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


_HUB_MIXED_SLOTS = [
    {"index": 0, "status": "ready", "sku": "", "type": "PETG", "color": [255, 255, 255], "rfid": 1, "source": 2},
    {"index": 1, "status": "ready", "sku": "AHPLBK-107", "type": "PLA", "color": [10, 10, 10], "rfid": 2, "source": 2},
    {"index": 2, "status": "empty", "sku": "", "type": "", "color": [0, 0, 0], "rfid": 1, "source": 3},
    {"index": 3, "status": "empty", "sku": "", "type": "", "color": [0, 0, 0], "rfid": 1, "source": 3},
]


def build_mixed_hub(current_filament=""):
    """One untagged gate (0), one RFID-locked gate (1), two empty."""
    return {
        "current_filament": current_filament,
        "filament_hubs": [
            {
                "id": 0,
                "status": "ready",
                "temp": 25,
                "slots": [dict(slot) for slot in _HUB_MIXED_SLOTS],
            }
        ],
    }


class PendingTask:
    """Task stub that keeps its coroutine alive so a test can await it."""

    def cancel(self):
        return None

    def done(self):
        return False

    def add_done_callback(self, cb):
        self._cb = cb


class CollectingEventLoop:
    """Captures coroutines scheduled with create_task instead of discarding them,
    so tests can drive the fire-and-forget activation path to completion."""

    def __init__(self):
        self.coros = []
        # delay_callback timers as (delay, callback); recorded, never fired.
        self.timers = []

    def create_task(self, coro):
        self.coros.append(coro)
        return PendingTask()

    def delay_callback(self, delay, callback, *args):
        self.timers.append((delay, functools.partial(callback, *args)))

    async def drain(self):
        while self.coros:
            await self.coros.pop(0)


def make_fake_ace(
    module: types.ModuleType,
    gates: Sequence[Any],
    *,
    ttg_map: Optional[Sequence[int]] = None,
    endless_spool_groups: Optional[Sequence[int]] = None,
    **attrs: Any,
) -> Any:
    """A real ``MmuAce`` with one unit holding ``gates`` and one tool per gate.

    Defaults to the identity tool map and no endless-spool groups. Every list
    is a fresh copy: ``MmuAce`` keeps ``ttg_map`` and ``endless_spool_groups``
    as class-level lists, so sharing them would leak state between tests.
    ``attrs`` set any other field (``enabled``, ``gate``, ``loaded_gate``...).
    """
    ace = module.MmuAce()
    ace.units = [types.SimpleNamespace(gates=list(gates))]
    ace.tools = [types.SimpleNamespace() for _ in gates]
    ace.ttg_map = list(range(len(gates)) if ttg_map is None else ttg_map)
    ace.endless_spool_groups = list(
        [0] * len(gates) if endless_spool_groups is None else endless_spool_groups
    )
    for name, value in attrs.items():
        setattr(ace, name, value)
    return ace
