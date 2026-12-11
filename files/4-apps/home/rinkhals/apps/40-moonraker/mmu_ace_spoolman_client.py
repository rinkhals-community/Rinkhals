"""Every request mmu_ace makes to Spoolman, through Moonraker's [spoolman] component.

Split out of the spool matcher so it holds policy only (which spool fits a
gate) while this owns transport: the URL, status handling, the query cache,
paging, and whether Spoolman answered last time. It also keeps what Spoolman
calls each spool (SpoolInfo), which mmu_ace uses to name a gate the SKU parse
could not.

No event loop of its own: every call is a plain awaitable, and the caller
decides when to make it. The one background job, a spool naming lookup, is
handed to the caller's spawn.
"""

import inspect
import logging
import time

from collections import OrderedDict
from dataclasses import dataclass

from typing import Any, Awaitable, Callable, ClassVar, Coroutine, Dict, Optional, Set, Tuple
from urllib.parse import quote

@dataclass
class SpoolInfo:
    """What Spoolman calls one spool; empty fields are None."""
    vendor: Optional[str]
    name: Optional[str]
    # time.monotonic() when Spoolman said so.
    fetched: float

    @classmethod
    def from_spool(cls, spool: dict) -> "SpoolInfo":
        """The naming fields of a Spoolman spool (its raw JSON)."""
        filament = spool.get("filament") or {}
        vendor = ((filament.get("vendor") or {}).get("name") or "").strip()
        name = (filament.get("name") or "").strip()
        return cls(vendor=vendor or None, name=name or None, fetched=time.monotonic())


@dataclass(frozen=True)
class SpoolInfoTiming:
    """How the caller wants spool naming refreshed: how long an answer is
    trusted before Spoolman is asked again, and how long a lookup that failed
    or found no such spool is left alone."""
    ttl_s: float
    retry_s: float


def filament_name(vendor: str, name: str) -> str:
    """Vendor and Spoolman's filament name, without repeating the vendor."""
    if vendor and not name.casefold().startswith(vendor.casefold()):
        return f"{vendor} {name}"
    return name


# A query's filters as Spoolman reads them: (name, value) pairs, in order.
QueryParams = Tuple[Tuple[str, str], ...]


@dataclass(frozen=True)
class FilamentQuery:
    """The /v1/filament filters mmu_ace searches by. Unset filters are not sent.

    Spoolman answers an unknown filter with the unfiltered list, so a typo in a
    free-form dict would silently match everything; a field that does not exist
    here is a TypeError instead.
    """
    PATH: ClassVar[str] = "/v1/filament"

    article_number: Optional[str] = None
    material: Optional[str] = None
    color_hex: Optional[str] = None
    # 0 asks for the exact colour; it is sent, unlike an unset filter.
    color_similarity_threshold: Optional[float] = None

    def params(self) -> QueryParams:
        pairs = (
            ("article_number", self.article_number),
            ("material", self.material),
            ("color_hex", self.color_hex),
            ("color_similarity_threshold",
             None if self.color_similarity_threshold is None
             else f"{self.color_similarity_threshold:g}"),
        )
        return tuple((name, value) for name, value in pairs if value is not None)


@dataclass(frozen=True)
class SpoolQuery:
    """The /v1/spool filters mmu_ace searches by. Unset filters are not sent."""
    PATH: ClassVar[str] = "/v1/spool"

    # Spools of any of these filaments; Spoolman takes them comma-separated.
    filament_ids: Tuple[int, ...] = ()
    allow_archived: Optional[bool] = None

    def params(self) -> QueryParams:
        pairs: list = []
        if self.filament_ids:
            pairs.append(("filament.id", ",".join(str(int(i)) for i in self.filament_ids)))
        if self.allow_archived is not None:
            pairs.append(("allow_archived", "true" if self.allow_archived else "false"))
        return tuple(pairs)


class SpoolmanUnavailable(Exception):
    """Spoolman could not be reached or answered unusably.

    Distinct from "nothing matched": the caller must retry a gate that hit this,
    or one outage - most likely at boot, before Spoolman is up - would leave the
    gate marked as already considered and never matched again.
    """


class SpoolmanClient:
    """Moonraker's [spoolman] component, asked the way mmu_ace needs.

    The component is looked up on every call, never kept: [spoolman] can load
    after mmu_ace, and a client that cached "absent" at construction would never
    see it.
    """

    CACHE_S = 60.0
    # Cached query responses kept at once; bounds memory as well as staleness.
    CACHE_ENTRIES = 16
    # Spools per request. Bounds the JSON held at once: a library of any size is
    # walked a page at a time and only the matches are kept.
    PAGE_SIZE = 200
    # Refuse rather than page forever if Spoolman ignores limit/offset.
    MAX_PAGES = 200
    # A failed naming lookup is asked about again this long after retry_s, so
    # the spool is due when the timer fires.
    SPOOL_INFO_RETRY_MARGIN_S = 1.0

    def __init__(self, server,
                 spawn: Optional[Callable[[Coroutine[Any, Any, None]], Any]] = None,
                 on_spool_info: Optional[Callable[[int], None]] = None,
                 spool_info_timing: Optional[SpoolInfoTiming] = None):
        self.server = server
        # The caller's refresh policy for spool naming; without it no naming
        # lookup is ever due (clients built for the matcher alone).
        self.spool_info_timing = spool_info_timing
        # Runs a naming lookup in the background; without it none is started.
        self._spawn = spawn
        # Told the spool ID once a naming lookup leaves something to show.
        self._on_spool_info = on_spool_info
        # Short-lived per-query cache. Four gates rebuilt together usually ask
        # overlapping questions, and the answers cannot change that fast.
        self._cache: "OrderedDict[Tuple[str, QueryParams], Tuple[float, list]]" = OrderedDict()
        # What Spoolman calls each spool, by spool ID. Every spool fetched by ID
        # lands here, so what verifying a tag's spool had to read is not read a
        # second time to name it.
        self.spool_info: Dict[int, SpoolInfo] = {}
        self._spool_info_inflight: Set[int] = set()
        # Rate-limits a lookup that failed or found nothing.
        self._spool_info_failed_at: Dict[int, float] = {}
        # Spools whose failed lookup has a timer to ask again.
        self._spool_info_retrying: Set[int] = set()
        # What the last request that reached the network showed. A lookup can
        # return without asking (cache hit, nothing to ask), which must not be
        # taken for Spoolman having come back.
        self.reachable = True

    @property
    def configured(self) -> bool:
        """Whether Moonraker has a [spoolman] section loaded, right now."""
        return self.server.lookup_component("spoolman", None) is not None

    @property
    def active_spool_id(self) -> Optional[int]:
        """Moonraker's active spool; None when there is none or no [spoolman]."""
        return getattr(self.server.lookup_component("spoolman", None), "spool_id", None)

    def clear_cache(self) -> None:
        self._cache.clear()

    def _spoolman(self):
        spoolman = self.server.lookup_component("spoolman", None)
        if spoolman is None:
            raise SpoolmanUnavailable("no spoolman component")
        return spoolman

    def send_active_spool(self, spool_id: Optional[int]) -> Optional[Awaitable[Any]]:
        """Point Moonraker's active spool at spool_id now; None deactivates it.

        For callers that cannot await: the component is called at once, and
        whatever is left to wait for is handed back rather than awaited.
        Errors from the component propagate: activation is best-effort, and
        that is the caller's decision to make.
        """
        spoolman = self._spoolman()
        # Synchronous at the pinned Moonraker commit, but cheap to tolerate both.
        result = spoolman.set_active_spool(spool_id)
        return result if inspect.isawaitable(result) else None

    async def set_active_spool(self, spool_id: Optional[int]) -> None:
        """send_active_spool, awaited to the end."""
        left = self.send_active_spool(spool_id)
        if left is not None:
            await left

    async def get_spool(self, spool_id: int) -> Optional[dict]:
        """One spool by ID, or None if Spoolman says there is no such spool.

        Not /v1/spool?id=N: an unrecognised filter is answered with the unfiltered
        list, which would make any ID look like it exists. The by-ID route answers
        a dict, and its 404 is a definite "no" - unlike every other failure, which
        raises SpoolmanUnavailable so the caller retries.

        Uncached: it is asked once per change of the spool in a gate, and an
        archived or deleted spool should not stay bindable for a minute.
        """
        spoolman = self._spoolman()
        path = f"/v1/spool/{int(spool_id)}"
        try:
            response = await spoolman.http_client.get(
                f"{spoolman.spoolman_url}{path}", connect_timeout=2., request_timeout=4.
            )
            if response.status_code == 404:
                self.reachable = True
                return None
            if response.has_error():
                raise SpoolmanUnavailable(f"error response from {path}")
            body = response.json()
            if not isinstance(body, dict):
                raise SpoolmanUnavailable(f"{path} did not return a spool")
        except SpoolmanUnavailable:
            self.reachable = False
            raise
        except Exception as e:
            self.reachable = False
            raise SpoolmanUnavailable(f"{path}: {e}") from e
        self.reachable = True
        spool_id = body.get("id")
        if isinstance(spool_id, int) and spool_id > 0:
            self.spool_info[spool_id] = SpoolInfo.from_spool(body)
            self._spool_info_failed_at.pop(spool_id, None)
        return body

    def spool_info_due(self, spool_id: int) -> bool:
        """Whether to ask Spoolman what this spool is called: no fresh answer,
        no lookup running, and no recent failure. Never without [spoolman] or
        without spool_info_timing."""
        timing = self.spool_info_timing
        if timing is None or not self.configured:
            return False
        now = time.monotonic()
        info = self.spool_info.get(spool_id)
        if info and now - info.fetched < timing.ttl_s:
            return False
        if spool_id in self._spool_info_inflight:
            return False
        failed_at = self._spool_info_failed_at.get(spool_id)
        return failed_at is None or now - failed_at >= timing.retry_s

    def ensure_spool_info(self, spool_id: int) -> None:
        """Start a naming lookup for this spool in the background, if one is due.
        Marked in flight at once, so asking again before it runs starts none."""
        if self._spawn is None or not self.spool_info_due(spool_id):
            return
        self._spool_info_inflight.add(spool_id)
        self._spawn(self.refresh_spool_info(spool_id))

    async def refresh_spool_info(self, spool_id: int) -> Optional[SpoolInfo]:
        """Ask Spoolman what this spool is called; the naming known afterwards.

        A spool gone from Spoolman is dropped and not asked about again for
        spool_info_timing.retry_s. An outage rests the same way but keeps what was
        known, and is asked about again once that time has passed. When
        something is known afterwards, on_spool_info is told. Never raises.
        """
        self._spool_info_inflight.add(spool_id)
        try:
            if await self.get_spool(spool_id) is None:
                # Gone from Spoolman: back to the parse, and do not ask every poll.
                self.spool_info.pop(spool_id, None)
                self._spool_info_failed_at[spool_id] = time.monotonic()
        except SpoolmanUnavailable as e:
            self._spool_info_failed_at[spool_id] = time.monotonic()
            logging.info(f"Spoolman spool {spool_id}: details unavailable ({e}); "
                         "showing what the tag says")
            self._schedule_spool_info_retry(spool_id)
        except Exception as e:
            self._spool_info_failed_at[spool_id] = time.monotonic()
            logging.warning(f"[mmu_ace] Spoolman details for spool {spool_id} failed: {e}")
            self._schedule_spool_info_retry(spool_id)
        finally:
            self._spool_info_inflight.discard(spool_id)
        info = self.spool_info.get(spool_id)
        if info is not None and self._on_spool_info is not None:
            self._on_spool_info(spool_id)
        return info

    def _schedule_spool_info_retry(self, spool_id: int) -> None:
        """Ask about a spool again once retry_s has passed, one timer per spool.
        Nothing else would: a lookup is otherwise only started by a gate
        rebuild, and an idle ACE sends no hub update to cause one. A timer, not
        a sleeping task, so nothing waits on it."""
        if (self._spawn is None or self.spool_info_timing is None
                or spool_id in self._spool_info_retrying):
            return
        self._spool_info_retrying.add(spool_id)
        self.server.get_event_loop().delay_callback(
            self.spool_info_timing.retry_s + self.SPOOL_INFO_RETRY_MARGIN_S,
            self._retry_spool_info, spool_id)

    def _retry_spool_info(self, spool_id: int) -> None:
        """Timer: ask again if still due. A failure sets the next timer, so it
        keeps going while Spoolman is down and stops once it answers."""
        self._spool_info_retrying.discard(spool_id)
        self.ensure_spool_info(spool_id)

    async def _get(self, path: str, params: QueryParams) -> list:
        """One GET of a list against Spoolman.

        Raises SpoolmanUnavailable rather than returning empty, so a failed
        lookup is never mistaken for an empty inventory.

        Moonraker's spoolman component keeps no catalogue of its own and exposes
        no fetch, so this goes over its configured URL with its http client -
        which also means no second place to configure the Spoolman address.
        """
        spoolman = self._spoolman()

        key = (path, params)
        cached = self._cache.get(key)
        now = time.monotonic()
        if cached is not None and now - cached[0] < self.CACHE_S:
            return cached[1]

        # Commas are legal unencoded in a query value and Spoolman takes id
        # lists that way, so leave them readable in the logs.
        query_string = "&".join(f"{name}={quote(value, safe=',')}"
                                for name, value in params)
        url = f"{spoolman.spoolman_url}{path}?{query_string}"
        try:
            response = await spoolman.http_client.get(
                url, connect_timeout=2., request_timeout=4.
            )
            if response.has_error():
                raise SpoolmanUnavailable(f"error response from {path}")
            rows = response.json()
            if not isinstance(rows, list):
                raise SpoolmanUnavailable(f"{path} did not return a list")
        except SpoolmanUnavailable:
            self.reachable = False
            raise
        except Exception as e:
            self.reachable = False
            raise SpoolmanUnavailable(f"{path}: {e}") from e
        self.reachable = True
        self._cache[key] = (now, rows)
        while len(self._cache) > self.CACHE_ENTRIES:
            self._cache.popitem(last=False)
        return rows

    async def collect_spools(self, query: SpoolQuery, keep: Callable[[dict], bool]) -> list:
        """Page through /v1/spool, keeping only what `keep` accepts.

        Whatever the library holds, one page is the most JSON alive at once and
        only candidates are retained.
        """
        found: list = []
        for page in range(self.MAX_PAGES):
            rows = await self._get(query.PATH, query.params() + (
                ("limit", str(self.PAGE_SIZE)), ("offset", str(page * self.PAGE_SIZE))))
            found.extend(spool for spool in rows if keep(spool))
            if len(rows) < self.PAGE_SIZE:
                return found
        logging.warning("[mmu_ace] auto-match stopped reading the Spoolman catalogue after "
                        f"{self.MAX_PAGES} pages")
        return found

    async def get_filaments(self, query: FilamentQuery) -> list:
        """Filaments matching a query, capped so one request stays bounded.

        A backstop rather than a paging scheme: these queries are narrow enough
        that hitting the cap means something unexpected, and stopping short can
        only cost a match, never cause a wrong one.
        """
        rows = await self._get(query.PATH, query.params() + (("limit", str(self.PAGE_SIZE)),))
        if len(rows) >= self.PAGE_SIZE:
            logging.warning(f"[mmu_ace] auto-match: Spoolman returned {len(rows)} filaments for "
                            f"{query}; only the first {self.PAGE_SIZE} were considered")
        return rows
