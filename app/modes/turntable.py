"""Turntable mode: show whatever record is currently spinning.

A shazam2mqtt bridge listens to the turntable's audio capture and publishes each
recognized track to Home Assistant. On every refill this mode reads that sensor
and renders a "Now spinning" card: the album cover (resolved to the best
available scan, see :mod:`app.artwork`) over the track, artist, album and year.

Like ``now_playing`` it returns ``None`` -- "hold the current frame" -- whenever
nothing is spinning or the same track is still on, so the e-paper is not
reflashed every wake. Shazam re-recognizes the same side every few minutes, so
that dedupe is what keeps the panel still between tracks.
"""

from __future__ import annotations

import base64
import logging
from typing import Optional

from .. import artwork, home_assistant
from ..render import e1004, image_ops
from ..render.templates import render_turntable_html
from .base import ContentItem, ContentKind, Mode, ModeContext

logger = logging.getLogger(__name__)

#: Last rendered track signature per turntable entity. Module-level so it
#: survives the fresh Mode instances created on each generate() call (the
#: process is long-lived). Lost on restart -> one harmless re-render.
_LAST_SIG: dict[str, str] = {}


def _device_size(settings) -> tuple[int, int]:
    """Panel dimensions this device renders at."""
    if settings.device_type == "e1004":
        return e1004.E1004_WIDTH, e1004.E1004_HEIGHT
    return image_ops.TARGET_WIDTH, image_ops.TARGET_HEIGHT


def _data_uri(data: bytes) -> str:
    """Inline an encoded cover so the render needs no network access."""
    mime = "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


class TurntableMode(Mode):
    name = "turntable"
    description = "What's currently spinning on the turntable."
    periodic = True
    #: The card is mostly cover art (continuous tone), so the worker dithers it
    #: server-side to the exact panel palette and the device just packs it.
    epd_mode = "fastest"

    async def generate(self, ctx: ModeContext) -> Optional[ContentItem]:
        cfg = ctx.settings
        if not cfg.turntable_configured:
            return ContentItem(
                kind=ContentKind.text,
                title="Turntable",
                text=(
                    "Set HOME_ASSISTANT_URL, HOME_ASSISTANT_TOKEN and "
                    "TURNTABLE_ENTITY to enable the turntable mode."
                ),
            )

        track = await home_assistant.turntable_now_playing(ctx.http, cfg)
        if track is None:
            return None  # nothing spinning / unreachable -> hold the display.

        if _LAST_SIG.get(cfg.turntable_entity) == track.signature:
            return None  # same track still playing -> don't re-render.

        cover_uri: Optional[str] = None
        try:
            cover = await artwork.resolve_cover(
                ctx.http,
                track,
                artwork.target_px_for(_device_size(cfg)),
                allow_lookup=cfg.turntable_cover_lookup,
            )
            if cover:
                cover_uri = _data_uri(cover)
        except Exception:
            # Never lose the frame over artwork; the card degrades to a
            # captioned placeholder sleeve.
            logger.exception("turntable: cover resolution failed")

        _LAST_SIG[cfg.turntable_entity] = track.signature

        html = render_turntable_html(
            title=track.title,
            artist=track.artist,
            album=track.album,
            year=track.year,
            label=track.label,
            genre=track.genre,
            cover_uri=cover_uri,
        )
        caption = " — ".join(part for part in (track.title, track.artist) if part)
        return ContentItem(
            kind=ContentKind.html,
            title=caption or "Turntable",
            html=html,
        )
