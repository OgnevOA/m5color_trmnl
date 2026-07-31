"""Always-on listening-history recorder.

Consumes whichever :class:`~app.music.sources.TrackSource` is configured and
folds each recognition into the shared store. Runs once per process, entirely
independent of the display: it keeps recording while the panels are asleep, in
night mode, or showing something else entirely.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Optional

import httpx

from .. import artwork
from ..config import Settings
from ..home_assistant import TurntableTrack
from .sources import TrackSource, build_source
from .store import MusicHistory

logger = logging.getLogger(__name__)

#: Cover art is shown at thumbnail-to-card size in the web dashboard, so this is
#: plenty -- and it keeps the artwork lookups cheap. The turntable *display*
#: mode resolves its own, larger cover for the panel.
_COVER_TARGET_PX = 500


class TurntableRecorder:
    """Background task recording every track recognized from the turntable."""

    def __init__(
        self,
        history: MusicHistory,
        settings: Settings,
        http: httpx.AsyncClient,
        source: Optional[TrackSource] = None,
    ) -> None:
        self._history = history
        self._settings = settings
        self._http = http
        self._source = source or build_source(settings, http)
        self._task: Optional[asyncio.Task] = None

    @property
    def source_name(self) -> Optional[str]:
        return self._source.name if self._source else None

    def start(self) -> None:
        if self._task is not None or self._source is None:
            return
        self._task = asyncio.create_task(self._run(), name="turntable-recorder")
        logger.info(
            "Listening history recorder started (source: %s)", self._source.name
        )

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await self._task
        self._task = None
        logger.info("Listening history recorder stopped")

    async def _run(self) -> None:
        assert self._source is not None
        while True:
            try:
                async for track, observed_at in self._source.events():
                    if track is None:
                        # Nothing spinning, or the source could not be read.
                        # The open play is left alone: it closes naturally when
                        # a different record goes on, or by the gap rule.
                        continue
                    await self._record(track, observed_at)
            except asyncio.CancelledError:
                raise
            except Exception:
                # The source handles its own reconnects; this is the last-resort
                # guard so an unexpected error never kills history recording.
                logger.exception("Listening history: source failed; restarting")
                await asyncio.sleep(5)

    async def _record(self, track: TurntableTrack, observed_at) -> None:
        try:
            is_new, cover_id = await self._history.record(track, observed_at)
        except Exception:
            logger.exception("Listening history: could not record %s", track.title)
            return

        if not is_new:
            return  # same track still playing; nothing else to do

        logger.info(
            "Listening history: %s - %s%s",
            track.artist or "Unknown artist",
            track.title,
            f" [{track.album}]" if track.album else "",
        )
        await self._ensure_cover(track, cover_id)

    async def _ensure_cover(self, track: TurntableTrack, cover_id: str) -> None:
        """Fetch and cache this album's artwork the first time we see it."""
        try:
            if await self._history.has_cover(cover_id):
                return
            data = await artwork.resolve_cover(
                self._http,
                track,
                _COVER_TARGET_PX,
                allow_lookup=self._settings.turntable_cover_lookup,
            )
            if not data:
                return
            side = artwork.image_min_side(data)
            await self._history.save_cover(
                cover_id, data, width=side or None, height=side or None
            )
        except Exception:
            # Artwork is decoration; never let it interrupt recording.
            logger.exception("Listening history: cover fetch failed")
