"""Choosing a Spoolman spool for an ACE gate.

Split out of mmu_ace.py because it answers a question about the Spoolman
inventory rather than about the ACE: the controller decides *when* to ask, this
decides the answer and hands it back rather than applying it.
"""

import logging
from enum import StrEnum

from typing import Optional

from .mmu_ace_sku import NON_IDENTIFYING_SKUS, SkuFormat, SkuIdSetting, parse_sku_id_formats
# SpoolmanUnavailable is re-exported: callers catch it from here and from mmu_ace.
from .mmu_ace_spoolman_client import SpoolmanClient, SpoolmanUnavailable  # noqa: F401


class SpoolAutoMatch(StrEnum):
    """spool_auto_match: what to do with an unmapped gate. StrEnum, so a member
    still equals and prints as the setting's own text."""
    OFF = "off"  # never auto-assign (the default)
    UNIQUE = "unique"  # assign only when exactly one spool matches
    LATEST = "latest"  # break a tie by last_used

    @classmethod
    def parse(cls, raw) -> "SpoolAutoMatch":
        """The member for raw, case-insensitive; OFF for anything unknown."""
        try:
            return cls(str(raw).strip().lower())
        except ValueError:
            return cls.OFF


class MmuAceSpoolMatcher:
    """Matches an unmapped gate against the Spoolman inventory.

    Two tiers: the RFID SKU against ``article_number``, then material and colour.
    The SKU goes first because a hit is the right product by construction, but it
    is absent or uninformative more often than not - untagged gates have none,
    an OpenSpool tag only says "OPENSPOOL" on older ACE firmware (newer reports
    "OS-<spool_id>" or "OS-<chip UID>", which are unique per roll but are not an
    article number), and a stock Anycubic SKU is a product code shared by every
    roll of that product.

    Ambiguity is refused rather than guessed: "unique" returns nothing and the
    user picks, "latest" breaks the tie by last_used. Rolls of one product are
    interchangeable, so that guess is a contained one.

    Three things about Spoolman's API shape every query below, measured against
    0.26.1 rather than assumed:

    - text filters match partially and case-insensitively (material=PET returns
      every PETG; article_number=AHPETK-102 also returns AHPETK-1024);
    - an unrecognised filter is answered with 200 and the *unfiltered* list;
    - colour matching defaults to fuzzy, so it asks for threshold 0.

    Nothing a query returns is therefore trusted - every field is re-checked
    here - which also means an older Spoolman that ignores a filter costs extra
    rows rather than a wrong spool.
    """

    MODES = tuple(SpoolAutoMatch)
    # How many spools or filaments one request asks for; the client owns it.
    PAGE_SIZE = SpoolmanClient.PAGE_SIZE
    NON_IDENTIFYING_SKUS = NON_IDENTIFYING_SKUS

    def __init__(self, client: SpoolmanClient, mode: str = SpoolAutoMatch.OFF, sku_spool_id=SkuIdSetting.OFF,
                 sku_format: Optional[SkuFormat] = None):
        # Asks Spoolman; this decides what the answers mean.
        self.client = client
        # What a SKU says is the format's business; this only decides what to do with it.
        self.sku_format = sku_format if sku_format is not None else SkuFormat()
        self.mode = SpoolAutoMatch.parse(mode)
        # The SKU formats read as a spool ID: a setting string ("openspool,
        # spoolkid_ac", "all", "off") or a collection of format names.
        self.sku_spool_id: frozenset = parse_sku_id_formats(sku_spool_id)

    @property
    def enabled(self) -> bool:
        return self.mode != SpoolAutoMatch.OFF

    @property
    def sku_spool_id_enabled(self) -> bool:
        return bool(self.sku_spool_id)

    def spool_id_from_sku(self, sku: str) -> Optional[int]:
        """The Spoolman spool ID a SKU claims to carry under sku_spool_id, or None.

        Purely syntactic (see SkuFormat.spool_id): whether that spool exists and
        fits the gate is decided by spool_from_sku.
        """
        return self.sku_format.spool_id(sku, self.sku_spool_id)

    def sku_unread_reason(self, sku: str) -> Optional[str]:
        """Why a SKU gives no spool ID under sku_spool_id, or None (see SkuFormat.unread_reason)."""
        return self.sku_format.unread_reason(sku, self.sku_spool_id)

    async def spool_from_sku(self, gate, gate_index: int) -> Optional[int]:
        """The spool a tag names for this gate, once Spoolman agrees, or None.

        A tag is something a person (or firmware) wrote, so the ID is checked
        before it is trusted: the spool must exist, not be archived, and be the
        gate's material. None is "do not bind", whatever the reason; only an
        unusable answer from Spoolman raises SpoolmanUnavailable, so the caller
        retries an outage but not a spool that simply is not there.
        """
        sku = (getattr(gate, "sku", "") or "").strip()
        spool_id = self.spool_id_from_sku(sku)
        if spool_id is None:
            return None
        # Name the format in every line below: under "all" it is what tells you
        # which format to turn off if a tag is read that should not have been.
        sku_format = (self.sku_format.identify(sku) or ("?",))[0]
        named = f"SKU {sku} ({sku_format}) names Spoolman spool {spool_id}"

        material = (getattr(gate, "material", "") or "").strip()
        if not material or material.lower() == "unknown":
            logging.info(f"Gate {gate_index}: {named}, "
                         "but the gate has no material to check it against - not binding")
            return None

        spool = await self.client.get_spool(spool_id)
        if spool is None:
            logging.info(f"Gate {gate_index}: {named}, "
                         "which does not exist - not binding")
            return None
        if spool.get("archived"):
            logging.info(f"Gate {gate_index}: {named}, "
                         "which is archived - not binding")
            return None
        spool_material = ((spool.get("filament") or {}).get("material") or "").strip()
        if spool_material.casefold() != material.casefold():
            logging.info(f"Gate {gate_index}: {named}, "
                         f"but it is {spool_material or 'of no material'} and the gate "
                         f"holds {material} - not binding")
            return None

        logging.info(f"Gate {gate_index}: {named}, "
                     "which checks out")
        return spool_id

    async def match(self, gate, gate_index: int) -> Optional[int]:
        """The Spoolman spool this gate should be assigned, or None.

        Returns rather than assigns, so that refusing to guess and finding
        nothing are the same answer to the caller.
        """
        sku = (getattr(gate, "sku", "") or "").strip()
        fingerprint = self.fingerprint(gate)
        if not sku and fingerprint is None:
            return None

        # SKU first: a hit is the right product by construction, so colour is
        # never consulted.
        described = ""
        candidates = await self._candidates_by_sku(sku)
        if candidates:
            described = f"SKU {sku}"
        elif fingerprint is not None:
            material, colour = fingerprint
            candidates = await self._candidates_by_fingerprint(material, colour)
            described = f"{material} #{colour}"

        if not candidates:
            # Info, not debug: Moonraker runs at INFO, so a debug line is never
            # written and the documented grep finds nothing. Affordable now that
            # matching only runs when the spool in a gate changes.
            logging.info(f"Gate {gate_index}: auto-match found no Spoolman spool "
                         f"for {described or 'this filament'}")
            return None

        if len(candidates) > 1:
            ids = sorted(s.get("id") for s in candidates if isinstance(s.get("id"), int))
            if self.mode != SpoolAutoMatch.LATEST:
                logging.info(f"Gate {gate_index}: auto-match found several spools {ids} "
                             f"for {described}, leaving it unassigned - pick one yourself")
                return None
            candidates.sort(key=lambda s: (s.get("last_used") or "", s.get("id") or 0))
            logging.info(f"Gate {gate_index}: auto-match found several spools {ids} "
                         f"for {described}, choosing the most recently used")

        spool_id = candidates[-1].get("id")
        if not isinstance(spool_id, int) or spool_id <= 0:
            return None

        logging.info(f"Gate {gate_index}: auto-matched to Spoolman spool {spool_id} "
                     f"by {described}")
        return spool_id

    @staticmethod
    def identity(gate, sku: str) -> tuple:
        """Everything a match depends on, for telling one spool from the next.

        Two gates reading the same tuple would get the same answer, so there is
        no point asking twice - see the caller in mmu_ace.py.
        """
        return (
            (sku or "").strip(),
            (getattr(gate, "material", "") or "").strip().upper(),
            tuple((getattr(gate, "color", None) or [])[:3]),
        )

    @staticmethod
    def fingerprint(gate) -> Optional[tuple]:
        """(material, RRGGBB) for a gate, or None when there is nothing to match on.

        A gate with no material is not yet described - an untagged slot reads that
        way until it is set on the ACE screen, and its colour defaults to black,
        which would collide with every real black spool. Refuse rather than guess.
        """
        material = (getattr(gate, "material", "") or "").strip()
        if not material or material.lower() == "unknown":
            return None
        colour = gate.color
        if not colour or len(colour) < 3 or not any(colour[:3]):
            return None
        return material.upper(), "{:02X}{:02X}{:02X}".format(*colour[:3])

    async def _spools_of(self, filaments: list) -> list:
        """Every spool belonging to these filaments, in one query where possible.

        filament.id takes a comma-separated list, so N filaments cost one request
        rather than N. Archived spools are retired on purpose, so they are left out.
        """
        ids = [f.get("id") for f in filaments if f.get("id")]
        if not ids:
            return []
        wanted = {str(i) for i in ids}
        return await self.client.collect_spools(
            {"filament.id": ",".join(str(i) for i in ids), "allow_archived": "false"},
            lambda s: str((s.get("filament") or {}).get("id")) in wanted
            and not s.get("archived"))

    async def _candidates_by_sku(self, sku: str) -> list:
        """Spools whose filament carries this exact product code.

        article_number is on the filament, not the spool, so this narrows to a
        product; picking between its rolls is the ambiguity match() handles.
        """
        if not sku or sku.upper() in self.NON_IDENTIFYING_SKUS:
            return []
        rows = await self.client.get_filaments({"article_number": sku})
        exact = [f for f in rows if (f.get("article_number") or "").strip() == sku]
        return await self._spools_of(exact)

    async def _candidates_by_fingerprint(self, material: str, colour: str) -> list:
        """Spools of this material and this exact colour.

        Both narrow server-side, because colour is filterable on /filament even
        though it is not on /spool. Asking for threshold 0 keeps the result
        small; the exact re-check below is what makes it right.
        """
        rows = await self.client.get_filaments({
            "material": material,
            "color_hex": colour,
            "color_similarity_threshold": 0,
        })
        exact = [f for f in rows
                 if (f.get("material") or "").strip().upper() == material
                 and (f.get("color_hex") or "").strip().upper()[:6] == colour]
        return await self._spools_of(exact)

    @staticmethod
    def _matches_fingerprint(spool: dict, material: str, colour: str) -> bool:
        filament = spool.get("filament") or {}
        return ((filament.get("material") or "").strip().upper() == material
                and (filament.get("color_hex") or "").strip().upper()[:6] == colour)
