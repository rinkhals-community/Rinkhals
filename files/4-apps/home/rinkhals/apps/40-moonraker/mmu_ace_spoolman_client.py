"""Every request mmu_ace makes to Spoolman, through Moonraker's [spoolman] component.

Split out of the spool matcher so it holds policy only (which spool fits a
gate) while this owns transport: the URL, status handling, the query cache,
paging, and whether Spoolman answered last time.

No tasks and no event loop: every call is a plain awaitable, and the caller
decides when to make it.
"""

import inspect
import logging
import time

from collections import OrderedDict

from typing import Any, Awaitable, Callable, Optional
from urllib.parse import quote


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

    def __init__(self, server):
        self.server = server
        # Short-lived per-query cache. Four gates rebuilt together usually ask
        # overlapping questions, and the answers cannot change that fast.
        self._cache: "OrderedDict[tuple, tuple]" = OrderedDict()
        # Told of every spool fetched by ID, so what verifying a tag's spool had to
        # read is not read a second time to describe it.
        self.on_spool: Optional[Callable[[dict], Any]] = None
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
        if self.on_spool is not None:
            self.on_spool(body)
        return body

    async def _get(self, path: str, params: dict) -> list:
        """One GET against Spoolman.

        Raises SpoolmanUnavailable rather than returning empty, so a failed
        lookup is never mistaken for an empty inventory.

        Moonraker's spoolman component keeps no catalogue of its own and exposes
        no fetch, so this goes over its configured URL with its http client -
        which also means no second place to configure the Spoolman address.
        """
        spoolman = self._spoolman()

        key = (path, tuple(sorted(params.items())))
        cached = self._cache.get(key)
        now = time.monotonic()
        if cached is not None and now - cached[0] < self.CACHE_S:
            return cached[1]

        # Commas are legal unencoded in a query value and Spoolman takes id
        # lists that way, so leave them readable in the logs.
        query = "&".join(f"{k}={quote(str(v), safe=',')}" for k, v in params.items())
        url = f"{spoolman.spoolman_url}{path}" + (f"?{query}" if query else "")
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

    async def collect_spools(self, params: dict, keep: Callable[[dict], bool]) -> list:
        """Page through /v1/spool, keeping only what `keep` accepts.

        Whatever the library holds, one page is the most JSON alive at once and
        only candidates are retained.
        """
        found: list = []
        for page in range(self.MAX_PAGES):
            rows = await self._get("/v1/spool", dict(
                params, limit=self.PAGE_SIZE, offset=page * self.PAGE_SIZE))
            found.extend(spool for spool in rows if keep(spool))
            if len(rows) < self.PAGE_SIZE:
                return found
        logging.warning("[mmu_ace] auto-match stopped reading the Spoolman catalogue after "
                        f"{self.MAX_PAGES} pages")
        return found

    async def get_filaments(self, params: dict) -> list:
        """Filaments matching a query, capped so one request stays bounded.

        A backstop rather than a paging scheme: these queries are narrow enough
        that hitting the cap means something unexpected, and stopping short can
        only cost a match, never cause a wrong one.
        """
        rows = await self._get("/v1/filament", dict(params, limit=self.PAGE_SIZE))
        if len(rows) >= self.PAGE_SIZE:
            logging.warning(f"[mmu_ace] auto-match: Spoolman returned {len(rows)} filaments for "
                            f"{params}; only the first {self.PAGE_SIZE} were considered")
        return rows
