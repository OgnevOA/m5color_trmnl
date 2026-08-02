"""Filling the shelf in: sleeves, track lists, years, pressings.

Typing an album title is the part a person should have to do; the rest the
catalogue knows. This module owns every write to the shelf file -- the web UI's
edits and the background lookups both go through it, behind one lock, so a
record being enriched while it is being renamed cannot lose either change.

The background pass is deliberately slow. MusicBrainz allows about a request a
second, a record costs two, and nothing here is urgent: a shelf fills itself in
over a couple of minutes after first run and then never again, since a record
that has been looked up is skipped forever after.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from dataclasses import replace
from typing import Iterable, Optional, Protocol

import httpx

from . import catalogue
from .shelf import ShelfFile, ShelfRecord

logger = logging.getLogger(__name__)

#: Pause between records in the background pass. The lookups inside are already
#: rate-limited; this is just politeness on top of it.
_PAUSE_SECONDS = 1.0

#: How long to wait after startup before filling anything in, so a boot is not
#: competing with itself.
_STARTUP_DELAY_SECONDS = 20.0

#: How often to reconsider records the catalogue could not place. Rare enough to
#: cost nothing, often enough that a record added to MusicBrainz, or a lookup
#: that failed while the network was down, is picked up without a restart.
_RETRY_INTERVAL_SECONDS = 6 * 60 * 60


class CoverStore(Protocol):
    """The part of the history store the shelf needs: somewhere to put sleeves."""

    async def save_cover(
        self, cover_id: str, data: bytes, *, source: Optional[str] = None
    ) -> None: ...


async def fill(
    http: httpx.AsyncClient,
    record: ShelfRecord,
    *,
    release_group_id: Optional[str] = None,
) -> tuple[ShelfRecord, Optional[bytes]]:
    """Look a record up and return it completed, alongside its sleeve.

    With ``release_group_id`` the catalogue is not searched at all -- that is
    the path taken when somebody picked a specific release out of the search
    results, and their choice is not to be second-guessed.

    A record the catalogue cannot place is returned unchanged, keeping the name
    that was typed rather than acquiring a plausible-looking wrong one.
    """
    if release_group_id:
        release = await catalogue.detail(http, release_group_id)
        year, rgid = release.year, release_group_id
    else:
        found = await catalogue.lookup(
            http, record.album, record.artist, record.aliases
        )
        if not found.found:
            logger.info("Shelf: no catalogue match for %s", record.line())
            return record, None
        release = found.release
        year = catalogue.released(found.candidate, release)
        rgid = found.candidate.id

    art = await catalogue.cover(http, rgid, catalogue.COVER_PX)
    filled = replace(
        record,
        year=year or record.year,
        tracks=release.tracks or record.tracks,
        alt_tracks=release.alt_tracks or record.alt_tracks,
        label=release.label or record.label,
        format=release.format or record.format,
        discs=release.discs or record.discs,
        mb_release_group=rgid,
        mb_release=release.release_id,
        has_cover=bool(art) or record.has_cover,
    )
    logger.info(
        "Shelf: %s -> %d tracks (+%d), %s",
        filled.line(),
        len(filled.tracks),
        len(filled.alt_tracks),
        filled.format or "unknown pressing",
    )
    return filled, art


class ShelfEnricher:
    """Background filler and the single writer of the shelf file."""

    def __init__(
        self,
        shelf: ShelfFile,
        covers: CoverStore,
        http: httpx.AsyncClient,
    ) -> None:
        self._shelf = shelf
        self._covers = covers
        self._http = http
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._task: Optional[asyncio.Task] = None

    # -- lifecycle ---------------------------------------------------------- #
    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._task
        self._task = None

    def nudge(self) -> None:
        """Ask for another pass, after the shelf has been edited."""
        self._wake.set()

    # -- writes ------------------------------------------------------------- #
    async def replace_all(self, records: Iterable[ShelfRecord]) -> None:
        async with self._lock:
            self._shelf.write(records)
        self.nudge()

    async def save_text(self, text: str) -> None:
        """Replace the shelf from the line format (the bulk-paste path)."""
        async with self._lock:
            self._shelf.save(text)
        self.nudge()

    async def add(
        self,
        album: str,
        artist: Optional[str],
        *,
        aliases: tuple[str, ...] = (),
        release_group_id: Optional[str] = None,
    ) -> ShelfRecord:
        """Add a record, looking it up before it lands on the shelf."""
        record = ShelfRecord(album=album, artist=artist, aliases=aliases)
        async with self._lock:
            if self._shelf.load().get(record.key) is not None:
                raise ValueError(f"{record.line()} is already on the shelf")

        filled, art = await fill(
            self._http, record, release_group_id=release_group_id
        )
        await self._store_cover(filled, art)
        await self._put(filled)
        return filled

    async def update(
        self,
        key: str,
        *,
        album: Optional[str] = None,
        artist: Optional[str] = None,
        aliases: Optional[tuple[str, ...]] = None,
        release_group_id: Optional[str] = None,
        refresh: bool = False,
    ) -> ShelfRecord:
        """Edit a record, optionally re-reading it from the catalogue.

        Renaming clears what the catalogue told us, because the old answer was
        about the old name: a shelf line corrected from "Doom" to "Doom Eternal"
        must not keep the first record's track list.
        """
        async with self._lock:
            current = self._shelf.load().get(key)
        if current is None:
            raise KeyError(key)

        edited = replace(
            current,
            album=album if album is not None else current.album,
            artist=artist if artist is not None else current.artist,
            aliases=aliases if aliases is not None else current.aliases,
        )
        renamed = edited.key != current.key

        art: Optional[bytes] = None
        if refresh or renamed or release_group_id:
            if renamed and not release_group_id:
                edited = replace(
                    edited,
                    tracks=(),
                    alt_tracks=(),
                    mb_release_group=None,
                    mb_release=None,
                )
            edited, art = await fill(
                self._http, edited, release_group_id=release_group_id
            )
            await self._store_cover(edited, art)

        await self._put(edited, drop=key)
        return edited

    async def remove(self, key: str) -> ShelfRecord:
        async with self._lock:
            shelf = self._shelf.load()
            record = shelf.get(key)
            if record is None:
                raise KeyError(key)
            self._shelf.write([r for r in shelf if r.key != key])
        return record

    async def _put(self, record: ShelfRecord, *, drop: Optional[str] = None) -> None:
        """Write one record back, in place if it is already there.

        Re-read under the lock rather than trusting the copy we started from:
        between a lookup beginning and ending, the shelf may well have been
        edited, and the record's own slot is the only part of it we own.
        """
        stale = {record.key, drop} - {None}
        async with self._lock:
            kept = [r for r in self._shelf.load() if r.key not in stale]
            self._shelf.write([*kept, record])

    # -- background pass ---------------------------------------------------- #
    async def _run(self) -> None:
        await asyncio.sleep(_STARTUP_DELAY_SECONDS)
        while True:
            try:
                await self._pass()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # keep the task alive whatever happens
                logger.warning("Shelf enrichment pass failed: %s", exc)

            self._wake.clear()
            # An edit wakes this immediately; otherwise there is nothing to do
            # until one, bar the occasional retry of what could not be placed.
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(
                    self._wake.wait(), timeout=_RETRY_INTERVAL_SECONDS
                )

    async def _pass(self) -> None:
        """Fill in every record the catalogue has not been asked about yet."""
        async with self._lock:
            pending = [r.key for r in self._shelf.load() if not r.enriched]
        if not pending:
            return

        logger.info("Shelf: looking up %d record(s)", len(pending))
        for key in pending:
            async with self._lock:
                record = self._shelf.load().get(key)
            if record is None or record.enriched:
                continue

            filled, art = await fill(self._http, record)
            if filled.enriched:
                await self._store_cover(filled, art)
                await self._put(filled)
            await asyncio.sleep(_PAUSE_SECONDS)

    async def _store_cover(self, record: ShelfRecord, art: Optional[bytes]) -> None:
        if not art:
            return
        with contextlib.suppress(Exception):
            await self._covers.save_cover(record.art_id, art, source="coverartarchive")
