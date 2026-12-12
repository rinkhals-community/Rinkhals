"""SpoolmanClient: every request mmu_ace makes to Spoolman, through Moonraker's
[spoolman] component.

Transport only: URLs, status handling, the query cache, paging and what
``reachable`` reports. Which spool fits a gate is the matcher's business and is
tested in test_mmu_ace.py.

Written before the client exists (plan step S1): until
mmu_ace_spoolman_client.py lands, every test here is skipped with the import
error as the reason.
"""

import importlib
import logging
import unittest
from typing import Any, Optional
from unittest import mock

from mmu_ace_fakes import (
    DummyHttpResponse,
    DummyServer,
    DummySpoolman,
    load_mmu_ace_module,
)

MMU_ACE = load_mmu_ace_module()
CLIENT_MODULE_NAME = "testsupport.moonraker.components.mmu_ace_spoolman_client"
MATCHER_MODULE_NAME = "testsupport.moonraker.components.mmu_ace_spool_matcher"

try:
    CLIENT: Any = importlib.import_module(CLIENT_MODULE_NAME)
    MISSING_REASON = ""
except ModuleNotFoundError as missing:
    CLIENT = None
    MISSING_REASON = f"mmu_ace_spoolman_client not written yet (plan S2): {missing}"

BASE_URL = "http://spoolman.test/api"


def _spool(spool_id: int, material: str = "PLA", archived: bool = False) -> dict:
    return {
        "id": spool_id, "archived": archived, "last_used": None,
        "filament": {"id": spool_id, "material": material, "color_hex": "FF0000",
                     "article_number": None, "name": f"spool {spool_id}"},
    }


@unittest.skipIf(CLIENT is None, MISSING_REASON)
class _ClientTestBase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.server = DummyServer()
        self.client = CLIENT.SpoolmanClient(self.server)

    def _add_spoolman(self, awaitable: bool = False) -> DummySpoolman:
        return self.server.add_spoolman(awaitable=awaitable)

    def _serve(self, spoolman: DummySpoolman, response: DummyHttpResponse) -> None:
        """Answer every request with ``response``, still logging the URL."""
        http = spoolman.http_client

        async def get(url: str, **kwargs: Any) -> DummyHttpResponse:
            http.requested.append(url)
            return response

        http.get = get


class SpoolmanClientShapeTests(_ClientTestBase):
    def test_limits_are_the_matchers_old_ones(self):
        self.assertEqual(
            (CLIENT.SpoolmanClient.CACHE_S, CLIENT.SpoolmanClient.CACHE_ENTRIES,
             CLIENT.SpoolmanClient.PAGE_SIZE, CLIENT.SpoolmanClient.MAX_PAGES),
            (60.0, 16, 200, 200),
        )

    def test_one_unavailable_exception_class_everywhere(self):
        matcher = importlib.import_module(MATCHER_MODULE_NAME)
        self.assertIs(matcher.SpoolmanUnavailable, CLIENT.SpoolmanUnavailable)
        self.assertIs(MMU_ACE.SpoolmanUnavailable, CLIENT.SpoolmanUnavailable)

    def test_reachable_until_a_request_says_otherwise(self):
        self.assertTrue(self.client.reachable)


class SpoolmanClientConfiguredTests(_ClientTestBase):
    def test_not_configured_without_the_component(self):
        self.assertFalse(self.client.configured)

    def test_a_component_loaded_after_the_client_is_seen(self):
        self.assertFalse(self.client.configured)

        self._add_spoolman()

        self.assertTrue(self.client.configured)

    async def test_every_call_raises_unavailable_without_the_component(self):
        calls = {
            "set_active_spool": lambda: self.client.set_active_spool(3),
            "get_spool": lambda: self.client.get_spool(3),
            "get_filaments": lambda: self.client.get_filaments(CLIENT.FilamentQuery(material="PLA")),
            "collect_spools": lambda: self.client.collect_spools(CLIENT.SpoolQuery(), lambda spool: True),
        }
        for name, call in calls.items():
            with self.subTest(name), self.assertRaises(CLIENT.SpoolmanUnavailable):
                await call()

    async def test_a_component_loaded_late_is_used_for_requests(self):
        spoolman = self._add_spoolman()
        spoolman.http_client.set_spools([_spool(3)])

        self.assertEqual((await self.client.get_spool(3))["id"], 3)


class SpoolmanClientActiveSpoolTests(_ClientTestBase):
    async def test_sets_the_active_spool_on_a_synchronous_component(self):
        spoolman = self._add_spoolman()

        await self.client.set_active_spool(5)

        self.assertEqual(spoolman.activated, [5])

    async def test_awaits_an_awaitable_component(self):
        spoolman = self._add_spoolman(awaitable=True)
        awaited: list = []

        class Recorded:
            def __await__(self):
                awaited.append(True)
                yield from ()

        recorded_set = spoolman.set_active_spool

        def set_active_spool(spool_id: Optional[int]):
            recorded_set(spool_id)
            return Recorded()

        spoolman.set_active_spool = set_active_spool

        await self.client.set_active_spool(5)

        self.assertEqual((spoolman.activated, awaited), ([5], [True]))

    async def test_none_clears_the_active_spool(self):
        spoolman = self._add_spoolman()

        await self.client.set_active_spool(None)

        self.assertEqual(spoolman.activated, [None])

    async def test_a_failing_component_raises_to_the_caller(self):
        spoolman = self._add_spoolman()

        def broken(spool_id: Optional[int]):
            raise RuntimeError("spoolman is down")

        spoolman.set_active_spool = broken

        with self.assertRaises(Exception):
            await self.client.set_active_spool(5)


class SpoolmanClientSendActiveSpoolTests(_ClientTestBase):
    """send_active_spool calls the component at once, for callers that cannot
    await: what is left to wait for comes back instead of being awaited."""

    def test_a_synchronous_component_is_called_now_and_nothing_is_left(self):
        spoolman = self._add_spoolman()

        self.assertIsNone(self.client.send_active_spool(None))
        self.assertEqual(spoolman.activated, [None])

    def test_an_awaitable_component_hands_back_what_to_await(self):
        spoolman = self._add_spoolman(awaitable=True)

        left = self.client.send_active_spool(4)

        self.assertEqual(spoolman.activated, [4])
        self.assertIsNotNone(left)

    def test_raises_unavailable_without_the_component(self):
        with self.assertRaises(CLIENT.SpoolmanUnavailable):
            self.client.send_active_spool(None)


class SpoolmanClientActiveSpoolIdTests(_ClientTestBase):
    def test_none_without_the_component(self):
        self.assertIsNone(self.client.active_spool_id)

    def test_none_before_any_spool_is_set(self):
        self._add_spoolman()

        self.assertIsNone(self.client.active_spool_id)

    def test_the_spool_moonraker_last_set(self):
        spoolman = self._add_spoolman()
        spoolman.set_active_spool(12)

        self.assertEqual(self.client.active_spool_id, 12)


class SpoolmanClientGetSpoolTests(_ClientTestBase):
    def setUp(self):
        super().setUp()
        self.spoolman = self._add_spoolman()
        self.spoolman.http_client.set_spools([_spool(7), _spool(8, archived=True)])

    async def test_asks_the_by_id_route(self):
        spool = await self.client.get_spool(7)

        self.assertEqual(spool["id"], 7)
        self.assertEqual(self.spoolman.http_client.requested, [f"{BASE_URL}/v1/spool/7"])

    async def test_archived_spools_are_still_returned(self):
        self.assertTrue((await self.client.get_spool(8))["archived"])

    async def test_a_404_is_none_and_counts_as_reachable(self):
        self.client.reachable = False

        self.assertIsNone(await self.client.get_spool(99))
        self.assertTrue(self.client.reachable)
        self.assertEqual(self.client.spool_info, {})

    async def test_an_error_status_raises_and_marks_unreachable(self):
        self.spoolman.http_client.spool_status = 500

        with self.assertRaises(CLIENT.SpoolmanUnavailable):
            await self.client.get_spool(7)
        self.assertFalse(self.client.reachable)

    async def test_an_answer_that_is_not_a_spool_raises(self):
        self._serve(self.spoolman, DummyHttpResponse([_spool(7)]))

        with self.assertRaises(CLIENT.SpoolmanUnavailable):
            await self.client.get_spool(7)
        self.assertFalse(self.client.reachable)

    async def test_a_transport_failure_raises_unavailable_with_the_cause(self):
        self.spoolman.http_client.fail = True

        with self.assertRaises(CLIENT.SpoolmanUnavailable) as raised:
            await self.client.get_spool(7)
        self.assertIsInstance(raised.exception.__cause__, RuntimeError)
        self.assertFalse(self.client.reachable)

    async def test_success_marks_reachable_again(self):
        self.client.reachable = False

        await self.client.get_spool(7)

        self.assertTrue(self.client.reachable)

    async def test_spools_by_id_are_not_cached(self):
        await self.client.get_spool(7)
        await self.client.get_spool(7)

        self.assertEqual(len(self.spoolman.http_client.requested), 2)


class SpoolmanClientQueryTests(_ClientTestBase):
    def setUp(self):
        super().setUp()
        self.spoolman = self._add_spoolman()
        self.http = self.spoolman.http_client
        self.http.set_spools([_spool(1), _spool(2, "PETG"), _spool(3)])

    async def test_filaments_are_asked_with_the_page_limit(self):
        rows = await self.client.get_filaments(CLIENT.FilamentQuery(material="PETG"))

        self.assertEqual([row["id"] for row in rows], [2])
        self.assertEqual(self.http.requested, [f"{BASE_URL}/v1/filament?material=PETG&limit=200"])

    async def test_spool_queries_list_filament_ids_with_readable_commas(self):
        await self.client.collect_spools(
            CLIENT.SpoolQuery(filament_ids=(1, 3), allow_archived=False), lambda spool: True)

        self.assertEqual(
            self.http.requested,
            [f"{BASE_URL}/v1/spool?filament.id=1,3&allow_archived=false&limit=200&offset=0"],
        )

    async def test_filament_query_values_are_encoded(self):
        await self.client.get_filaments(CLIENT.FilamentQuery(article_number="PLA+ X"))

        self.assertEqual(
            self.http.requested,
            [f"{BASE_URL}/v1/filament?article_number=PLA%2B%20X&limit=200"],
        )

    async def test_a_zero_threshold_is_sent(self):
        await self.client.get_filaments(CLIENT.FilamentQuery(
            material="PLA", color_hex="FF0000", color_similarity_threshold=0))

        self.assertEqual(
            self.http.requested,
            [f"{BASE_URL}/v1/filament?material=PLA&color_hex=FF0000"
             "&color_similarity_threshold=0&limit=200"],
        )

    async def test_an_empty_query_sends_only_the_page(self):
        await self.client.collect_spools(CLIENT.SpoolQuery(), lambda spool: True)

        self.assertEqual(self.http.requested, [f"{BASE_URL}/v1/spool?limit=200&offset=0"])

    async def test_an_error_status_raises_and_marks_unreachable(self):
        self._serve(self.spoolman, DummyHttpResponse([], 500))

        with self.assertRaises(CLIENT.SpoolmanUnavailable):
            await self.client.get_filaments(CLIENT.FilamentQuery(material="PLA"))
        self.assertFalse(self.client.reachable)

    async def test_an_answer_that_is_not_a_list_raises(self):
        self._serve(self.spoolman, DummyHttpResponse({"id": 1}))

        with self.assertRaises(CLIENT.SpoolmanUnavailable):
            await self.client.collect_spools(CLIENT.SpoolQuery(), lambda spool: True)
        self.assertFalse(self.client.reachable)

    async def test_a_transport_failure_raises_unavailable(self):
        self.http.fail = True

        with self.assertRaises(CLIENT.SpoolmanUnavailable):
            await self.client.get_filaments(CLIENT.FilamentQuery(material="PLA"))
        self.assertFalse(self.client.reachable)

    async def test_filaments_past_the_cap_are_dropped_with_a_warning(self):
        self.client.PAGE_SIZE = 2

        with self.assertLogs(level=logging.WARNING) as logs:
            rows = await self.client.get_filaments(CLIENT.FilamentQuery())

        self.assertEqual(len(rows), 2)
        self.assertIn("only the first 2 were considered", "\n".join(logs.output))


@unittest.skipIf(CLIENT is None, MISSING_REASON)
class SpoolmanQueryModelTests(unittest.TestCase):
    def test_a_filter_spoolman_is_not_asked_for_is_refused(self):
        with self.assertRaises(TypeError):
            CLIENT.FilamentQuery(note="x")
        with self.assertRaises(TypeError):
            CLIENT.SpoolQuery(material="PLA")

    def test_queries_are_frozen_and_hashable(self):
        query = CLIENT.FilamentQuery(material="PLA")
        with self.assertRaises(AttributeError):
            query.material = "PETG"
        self.assertEqual(hash(query), hash(CLIENT.FilamentQuery(material="PLA")))

    def test_unset_filters_are_left_out(self):
        self.assertEqual(CLIENT.FilamentQuery(material="PLA").params(), (("material", "PLA"),))
        self.assertEqual(CLIENT.SpoolQuery().params(), ())




def _named_spool(spool_id: int, vendor: Optional[str] = "Prusament",
                 name: Optional[str] = "PLA Galaxy Black") -> dict:
    spool = _spool(spool_id)
    spool["filament"]["name"] = name
    spool["filament"]["vendor"] = {"id": 1, "name": vendor} if vendor else None
    return spool


HAS_WHEN_BACK = CLIENT is not None and hasattr(CLIENT.SpoolmanClient, "when_back")
skip_without_when_back = unittest.skipUnless(
    HAS_WHEN_BACK, "SpoolmanClient does not tell waiters when Spoolman is back yet")


class SpoolmanClientSpoolInfoTests(_ClientTestBase):
    """What Spoolman says a spool is called, cached by spool ID. Lookups run
    on the caller's spawn, refreshed on the caller's timing."""

    def setUp(self):
        super().setUp()
        self.spoolman = self._add_spoolman()
        self.http = self.spoolman.http_client
        self.http.set_spools([_named_spool(7), _named_spool(8, vendor=None, name=" ")])
        self.spawned: list = []
        self.named: list = []
        self.client = CLIENT.SpoolmanClient(
            self.server, spawn=self.spawned.append, on_spool_info=self.named.append,
            spool_info_timing=CLIENT.SpoolInfoTiming(ttl_s=300.0, retry_s=30.0),
            **({"retry_s": 45.0} if HAS_WHEN_BACK else {}))

    def tearDown(self):
        # A retry left waiting by a test is never run.
        for coro in self.spawned:
            coro.close()
        super().tearDown()

    async def _run_spawned(self) -> None:
        while self.spawned:
            await self.spawned.pop(0)

    @property
    def _timers(self) -> list:
        return self.server.get_event_loop().timers

    def _fire_timers(self) -> None:
        """Each timer set so far fires. Nothing is aged: what a timer starts
        must not depend on rate limits having run out meanwhile."""
        timers = list(self._timers)
        self._timers.clear()
        for _delay, callback in timers:
            callback()

    @skip_without_when_back
    async def test_a_failed_lookup_is_asked_again_when_spoolman_reconnects(self):
        # No aging: the reconnect comes sooner than retry_s, and must not be
        # held back by the failed lookup's rate limit.
        self.http.fail = True
        self.client.ensure_spool_info(7)
        await self._run_spawned()

        self.http.fail = False
        self.client.on_spoolman_status_changed(True)
        await self._run_spawned()

        self.assertEqual(self.named, [7])

    @skip_without_when_back
    async def test_a_failed_lookup_is_asked_again_once_a_probe_is_answered(self):
        self.http.fail = True
        self.client.ensure_spool_info(7)
        await self._run_spawned()
        self.assertEqual([delay for delay, _ in self._timers], [45.0])

        self.http.fail = False
        self._fire_timers()
        await self._run_spawned()

        self.assertEqual(self.named, [7])
        self.assertTrue(any(url.endswith("/v1/health") for url in self.http.requested))
        self.assertEqual(self._timers, [], "nobody is waiting, so no probe")

    @skip_without_when_back
    async def test_a_probe_answered_with_a_client_error_counts_as_back(self):
        # An old Spoolman without /v1/health answers 404: still there.
        told = []
        self.client.when_back("x", lambda: told.append("x"))
        self._serve(self.spoolman, DummyHttpResponse({}, 404))

        self._fire_timers()
        await self._run_spawned()

        self.assertEqual(told, ["x"])

    @skip_without_when_back
    async def test_a_probe_answered_with_a_server_error_is_still_down(self):
        self.client.when_back("x", lambda: None)
        self._serve(self.spoolman, DummyHttpResponse({}, 503))

        self._fire_timers()
        await self._run_spawned()

        self.assertFalse(self.client.reachable)
        self.assertEqual(len(self._timers), 1)

    @skip_without_when_back
    async def test_the_probe_keeps_going_while_spoolman_is_down(self):
        self.http.fail = True
        self.client.ensure_spool_info(7)
        await self._run_spawned()

        self._fire_timers()
        await self._run_spawned()

        self.assertEqual(len(self._timers), 1)
        self.assertEqual(self.named, [])
        self.assertFalse(self.client.reachable)

    @skip_without_when_back
    async def test_one_request_per_retry_period_however_many_wait(self):
        self.http.fail = True
        with self.assertLogs(level=logging.INFO):
            await self.client.refresh_spool_info(7)
            await self.client.refresh_spool_info(8)
        self.client.when_back("other", lambda: None)
        self.assertEqual(len(self._timers), 1)

        # While down, a lookup that comes due waits for the probe instead.
        self.client._spool_info_failed_at.clear()
        self.client.ensure_spool_info(7)
        self.client.ensure_spool_info(9)
        before = len(self.http.requested)
        self._fire_timers()
        await self._run_spawned()

        self.assertEqual(len(self.http.requested) - before, 1)
        self.assertEqual(len(self._timers), 1)

    @skip_without_when_back
    async def test_waiters_are_told_once(self):
        told = []
        self.client.when_back("x", lambda: told.append("x"))
        self.client.when_back("x", lambda: told.append("x again"))

        self.client.on_spoolman_status_changed(True)
        await self._run_spawned()
        self.client.on_spoolman_status_changed(True)
        await self._run_spawned()

        self.assertEqual(told, ["x again"])

    @skip_without_when_back
    async def test_a_disconnect_tells_nobody(self):
        told = []
        self.client.when_back("x", lambda: told.append("x"))

        self.client.on_spoolman_status_changed(False)
        await self._run_spawned()

        self.assertEqual(told, [])

    @skip_without_when_back
    async def test_a_request_answered_meanwhile_tells_the_waiters(self):
        self.http.fail = True
        await self.client.refresh_spool_info(7)
        self.http.fail = False

        await self.client.get_spool(8)
        await self._run_spawned()

        self.assertIn(7, self.named)

    @skip_without_when_back
    async def test_a_404_is_an_answer_too(self):
        told = []
        self.client.when_back("x", lambda: told.append("x"))

        self.assertIsNone(await self.client.get_spool(99))
        await self._run_spawned()

        self.assertEqual(told, ["x"])

    @skip_without_when_back
    async def test_a_waiter_that_raises_does_not_stop_the_others(self):
        told = []

        def broken():
            raise RuntimeError("boom")
        self.client.when_back("a", broken)
        self.client.when_back("b", lambda: told.append("b"))

        with self.assertLogs(level=logging.WARNING):
            self.client.on_spoolman_status_changed(True)
            await self._run_spawned()

        self.assertEqual(told, ["b"])

    @skip_without_when_back
    async def test_a_spool_named_meanwhile_is_not_asked_again(self):
        self.http.fail = True
        await self.client.refresh_spool_info(7)
        self.http.fail = False
        await self.client.refresh_spool_info(7)
        await self._run_spawned()
        requests = len(self.http.requested)

        self.client.on_spoolman_status_changed(True)
        await self._run_spawned()

        self.assertEqual(len(self.http.requested), requests)

    @skip_without_when_back
    async def test_a_spool_gone_from_spoolman_is_not_waited_on(self):
        self.http.set_spools([])
        self.client.ensure_spool_info(7)
        await self._run_spawned()

        self.assertEqual(self._timers, [])

    @skip_without_when_back
    async def test_no_probe_without_spawn_or_retry_s(self):
        timing = self.client.spool_info_timing
        for client in (CLIENT.SpoolmanClient(self.server, spool_info_timing=timing, retry_s=45.0),
                       CLIENT.SpoolmanClient(self.server, spawn=self.spawned.append,
                                             spool_info_timing=timing)):
            client.when_back("x", lambda: None)
        self.assertEqual(self._timers, [])

    @skip_without_when_back
    async def test_without_spawn_reconnect_still_tells_the_waiters(self):
        client = CLIENT.SpoolmanClient(self.server)
        told = []
        client.when_back("x", lambda: told.append("x"))

        client.on_spoolman_status_changed(True)

        self.assertEqual(told, ["x"])

    def _age(self, seconds: float) -> None:
        for info in self.client.spool_info.values():
            info.fetched -= seconds
        for spool_id in self.client._spool_info_failed_at:
            self.client._spool_info_failed_at[spool_id] -= seconds

    def test_naming_reads_vendor_and_name_with_blanks_as_none(self):
        info = CLIENT.SpoolInfo.from_spool(_named_spool(8, vendor="  ", name=" PLA "))
        self.assertIsNone(info.vendor)
        self.assertEqual(info.name, "PLA")

    def test_the_filament_name_does_not_repeat_the_vendor(self):
        self.assertEqual(CLIENT.filament_name("Prusament", "PLA Galaxy Black"),
                         "Prusament PLA Galaxy Black")
        self.assertEqual(CLIENT.filament_name("Prusament", "prusament PLA"), "prusament PLA")
        self.assertEqual(CLIENT.filament_name("", "PLA"), "PLA")

    async def test_any_spool_fetched_by_id_is_cached(self):
        await self.client.get_spool(7)

        self.assertEqual(self.client.spool_info[7].vendor, "Prusament")
        self.assertFalse(self.client.spool_info_due(7))

    async def test_spools_on_a_list_are_not_cached(self):
        await self.client.collect_spools(CLIENT.SpoolQuery(), lambda spool: True)

        self.assertEqual(self.client.spool_info, {})

    def test_an_unknown_spool_is_due_and_nothing_is_due_without_spoolman(self):
        self.assertTrue(self.client.spool_info_due(7))
        self.server._components.pop("spoolman")
        self.assertFalse(self.client.spool_info_due(7))

    async def test_refresh_returns_the_naming_and_it_expires(self):
        info = await self.client.refresh_spool_info(7)

        self.assertEqual((info.vendor, info.name), ("Prusament", "PLA Galaxy Black"))
        self.assertFalse(self.client.spool_info_due(7))
        self._age(self.client.spool_info_timing.ttl_s)
        self.assertTrue(self.client.spool_info_due(7))

    async def test_a_lookup_in_flight_is_not_due_again(self):
        during: list = []
        real_get_spool = self.client.get_spool

        async def get_spool(spool_id: int) -> Optional[dict]:
            during.append(self.client.spool_info_due(spool_id))
            return await real_get_spool(spool_id)

        self.client.get_spool = get_spool
        await self.client.refresh_spool_info(7)

        self.assertEqual(during, [False])

    async def test_a_spool_gone_from_spoolman_is_dropped_and_rests(self):
        await self.client.refresh_spool_info(7)
        self._age(self.client.spool_info_timing.ttl_s)
        self.http.set_spools([])

        self.assertIsNone(await self.client.refresh_spool_info(7))

        self.assertNotIn(7, self.client.spool_info)
        self.assertFalse(self.client.spool_info_due(7))
        self._age(self.client.spool_info_timing.retry_s)
        self.assertTrue(self.client.spool_info_due(7))

    async def test_ensure_starts_one_lookup_and_reports_it(self):
        self.client.ensure_spool_info(7)
        self.client.ensure_spool_info(7)   # in flight: not started twice
        self.assertEqual(len(self.spawned), 1)

        await self._run_spawned()

        self.assertEqual(self.named, [7])
        self.client.ensure_spool_info(7)   # fresh now
        self.assertEqual(self.spawned, [])

    async def test_a_spool_gone_from_spoolman_is_not_reported(self):
        self.http.set_spools([])

        self.client.ensure_spool_info(7)
        await self._run_spawned()

        self.assertEqual(self.named, [])

    def test_without_timing_no_lookup_is_due(self):
        client = CLIENT.SpoolmanClient(self.server, spawn=self.spawned.append)
        self.assertFalse(client.spool_info_due(7))
        client.ensure_spool_info(7)
        self.assertEqual(self.spawned, [])

    def test_the_callers_timing_decides_when_an_answer_is_stale(self):
        self.client.spool_info[7] = CLIENT.SpoolInfo("Prusament", "PLA", fetched=0.0)
        with mock.patch.object(CLIENT.time, "monotonic", return_value=299.0):
            self.assertFalse(self.client.spool_info_due(7))
        with mock.patch.object(CLIENT.time, "monotonic", return_value=300.0):
            self.assertTrue(self.client.spool_info_due(7))

    def test_without_spawn_no_lookup_is_started(self):
        client = CLIENT.SpoolmanClient(self.server)
        client.ensure_spool_info(7)
        self.assertEqual(client._spool_info_inflight, set())

    async def test_an_outage_rests_and_keeps_what_was_known(self):
        await self.client.refresh_spool_info(7)
        self._age(self.client.spool_info_timing.ttl_s)
        self.http.fail = True

        with self.assertLogs(level=logging.INFO) as logs:
            info = await self.client.refresh_spool_info(7)

        self.assertEqual(info.vendor, "Prusament")
        self.assertFalse(self.client.spool_info_due(7))
        self.assertIn("details unavailable", "\n".join(logs.output))


class SpoolmanClientPagingTests(_ClientTestBase):
    def setUp(self):
        super().setUp()
        self.spoolman = self._add_spoolman()
        self.http = self.spoolman.http_client
        self.http.set_spools([_spool(i, "PETG" if i % 2 else "PLA") for i in range(1, 6)])
        self.client.PAGE_SIZE = 2

    def _offsets(self) -> list:
        return [url.rsplit("offset=", 1)[1] for url in self.http.requested]

    async def test_pages_until_a_short_page_keeping_what_is_wanted(self):
        found = await self.client.collect_spools(
            CLIENT.SpoolQuery(), lambda spool: spool["filament"]["material"] == "PLA")

        self.assertEqual([spool["id"] for spool in found], [2, 4])
        self.assertEqual(self._offsets(), ["0", "2", "4"])

    async def test_a_full_last_page_costs_one_empty_request(self):
        self.http.set_spools([_spool(1), _spool(2), _spool(3), _spool(4)])

        found = await self.client.collect_spools(CLIENT.SpoolQuery(), lambda spool: True)

        self.assertEqual(len(found), 4)
        self.assertEqual(self._offsets(), ["0", "2", "4"])

    async def test_stops_after_max_pages_with_a_warning(self):
        self.client.MAX_PAGES = 2

        with self.assertLogs(level=logging.WARNING) as logs:
            found = await self.client.collect_spools(CLIENT.SpoolQuery(), lambda spool: True)

        self.assertEqual(len(found), 4)
        self.assertEqual(self._offsets(), ["0", "2"])
        self.assertIn("after 2 pages", "\n".join(logs.output))


class SpoolmanClientCacheTests(_ClientTestBase):
    def setUp(self):
        super().setUp()
        self.spoolman = self._add_spoolman()
        self.http = self.spoolman.http_client
        self.http.set_spools([_spool(1), _spool(2, "PETG")])
        self.now = 1000.0
        clock = mock.patch.object(CLIENT.time, "monotonic", lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)

    async def _ask(self, material: str = "PLA") -> list:
        return await self.client.get_filaments(CLIENT.FilamentQuery(material=material))

    async def test_the_same_query_within_a_minute_is_answered_from_the_cache(self):
        first = await self._ask()
        self.now += 59
        second = await self._ask()

        self.assertEqual(first, second)
        self.assertEqual(len(self.http.requested), 1)

    async def test_a_cached_answer_expires_after_a_minute(self):
        await self._ask()
        self.now += 60
        await self._ask()

        self.assertEqual(len(self.http.requested), 2)

    async def test_the_oldest_query_is_evicted_past_sixteen(self):
        for i in range(17):
            await self._ask(f"M{i}")
        await self._ask("M1")
        self.assertEqual(len(self.http.requested), 17)

        await self._ask("M0")

        self.assertEqual(len(self.http.requested), 18)

    async def test_clear_cache_forgets_every_answer(self):
        await self._ask()

        self.client.clear_cache()
        await self._ask()

        self.assertEqual(len(self.http.requested), 2)

    async def test_a_cache_hit_does_not_touch_reachable(self):
        await self._ask("PLA")
        self.http.fail = True
        with self.assertRaises(CLIENT.SpoolmanUnavailable):
            await self._ask("PETG")

        await self._ask("PLA")

        self.assertFalse(self.client.reachable)

    async def test_a_failed_query_is_not_cached(self):
        self.http.fail = True
        with self.assertRaises(CLIENT.SpoolmanUnavailable):
            await self._ask()
        self.http.fail = False

        await self._ask()

        self.assertEqual(len(self.http.requested), 2)
        self.assertTrue(self.client.reachable)


if __name__ == "__main__":
    unittest.main()
