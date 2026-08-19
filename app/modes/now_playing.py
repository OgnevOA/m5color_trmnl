"""Now Playing mode: a poster card for whatever the living room is watching.

Home Assistant knows a title and holds a thumbnail; that is not a poster. So on
each refill this reads the media_player, asks TMDB who made the thing, and
renders a card in the shape of a printed film poster: the credits set small
across the top, the title large beneath them, and the artwork as a square
filling the bottom three quarters of the panel. The five colours the artwork is
mostly made of run alongside the credits.

Everything degrades rather than fails. No TMDB key, no match, a player showing
a record instead of a film -- the same card renders from whatever Home Assistant
reported. Returning ``None`` means "hold the current frame", which covers
nothing playing and nothing changed, so the panel is not reflashed every wake.
"""

from __future__ import annotations

import base64
import logging
from typing import Optional

import httpx

from .. import home_assistant, tmdb
from ..config import Settings
from ..home_assistant import NowPlaying
from ..render.swatches import dominant_colors
from ..render.templates import render_now_playing_html
from .base import ContentItem, ContentKind, Mode, ModeContext

logger = logging.getLogger(__name__)

#: Last rendered signature per media_player entity. Module-level so it survives
#: the fresh Mode instances created on each generate() call (the process is
#: long-lived). Lost on restart -> one harmless re-render.
_LAST_SIG: dict[str, str] = {}

#: Cast names the card credits. Matches what fits the header on one line each.
_CAST_LIMIT = 4


def rendered_signature(entity: str) -> Optional[str]:
    """What the frame currently queued for ``entity`` was built from.

    The watcher in :mod:`app.services` compares this against what the player is
    showing to decide whether the queued frame is out of date. Sharing this one
    record, rather than the watcher keeping its own, means the two can never
    disagree about whether a rebuild is due.
    """
    return _LAST_SIG.get(entity)


def _data_uri(data: bytes) -> str:
    """Inline the artwork so the render needs no network access."""
    mime = "image/png" if data[:8] == b"\x89PNG\r\n\x1a\n" else "image/jpeg"
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def _credit(label: str, *values, css: str = "") -> Optional[dict]:
    """One credit column, or ``None`` when there is nothing to credit."""
    lines = [str(value).strip() for value in values if value and str(value).strip()]
    if not lines:
        return None
    return {"label": label, "lines": lines, "css": css}


def _film_credits(found: tmdb.Title) -> list[dict]:
    """Writer / director / cast, as a film poster sets them."""
    columns = [
        _credit("Written by", *found.writers[:2]),
        _credit("Directed by", *found.directors[:2]),
        _credit("Starring", *found.cast[:_CAST_LIMIT], css="np-credit-cast"),
    ]
    return [column for column in columns if column]


def _tv_credits(found: tmdb.Title) -> list[dict]:
    """Television credits its creators rather than a director per episode."""
    columns = [
        _credit("Created by", *found.directors[:2]),
        _credit("Starring", *found.cast[:_CAST_LIMIT], css="np-credit-cast"),
    ]
    return [column for column in columns if column]


def _reported_credits(playing: NowPlaying) -> list[dict]:
    """What the player itself said, for anything TMDB could not identify.

    A record playing through the same speakers is not a failure to be blank
    about: it gets the same card with the labels it deserves.
    """
    columns = [
        _credit("Artist", playing.artist),
        _credit("Album", playing.album, css="np-credit-cast"),
    ]
    if not any(columns):
        columns = [_credit("Source", playing.app)]
    return [column for column in columns if column]


async def _artwork(
    http: httpx.AsyncClient,
    settings: Settings,
    found: Optional[tmdb.Title],
    playing: NowPlaying,
) -> Optional[bytes]:
    """The largest artwork available: TMDB's if identified, else the player's.

    TMDB serves the uncapped rendition, which is what a 1200px square wants;
    ``entity_picture`` is whatever thumbnail the integration happens to cache,
    often 300px. The player's is the fallback, not the preference.
    """
    if found is not None and found.image_url:
        data = await tmdb.download(http, found.image_url)
        if data:
            return data

    if playing.picture:
        return await home_assistant.download_art(
            http,
            playing.picture,
            base=settings.home_assistant_url.rstrip("/"),
            headers={"Authorization": f"Bearer {settings.home_assistant_token}"},
        )
    return None


async def _identify(
    http: httpx.AsyncClient, settings: Settings, playing: NowPlaying
) -> Optional[tmdb.Title]:
    """Ask TMDB what this is, or ``None`` if it cannot say (or was not asked)."""
    catalogue = playing.lookup
    if not settings.tmdb_api_key or catalogue is None:
        return None

    if catalogue == "tv":
        # TMDB indexes the show, and the episode is fetched under it. A player
        # that names the show but fills in no series field (some report only a
        # title for a whole season) still has to search as a show, not a film.
        series = playing.series or playing.title
        episode_title = playing.title if playing.series else ""
    else:
        series, episode_title = None, playing.title

    return await tmdb.lookup(
        http,
        settings.tmdb_api_key,
        title=episode_title,
        language=settings.tmdb_language,
        year=playing.year,
        series=series,
        season=playing.season,
        episode=playing.episode,
    )


def _episode_line(playing: NowPlaying) -> Optional[str]:
    """"S2 E5 · The Ledge" from what the player reported, for an unmatched show."""
    parts = []
    if playing.season and playing.episode:
        parts.append(f"S{playing.season} E{playing.episode}")
    if playing.series and playing.title != playing.series:
        parts.append(playing.title)
    return " · ".join(parts) or None


async def build_card(
    http: httpx.AsyncClient, settings: Settings, playing: NowPlaying
) -> tuple[str, str]:
    """Render the card for ``playing``, returning ``(html, caption)``.

    Split out from :meth:`NowPlayingMode.generate` so the preview script can
    build a card without a queue, a device or a running Home Assistant.
    """
    found = await _identify(http, settings, playing)

    art = await _artwork(http, settings, found, playing)
    image_uri = _data_uri(art) if art else None
    swatches = dominant_colors(art) if art else []

    if found is not None:
        title, year, subtitle = found.title, found.year, found.subtitle
        credits = _tv_credits(found) if playing.kind == "tv" else _film_credits(found)
    else:
        title = playing.series or playing.title
        year, subtitle = playing.year, _episode_line(playing)
        credits = _reported_credits(playing)

    html = render_now_playing_html(
        title=title,
        badge=playing.app or "Now Playing",
        year=year,
        subtitle=subtitle,
        credits=credits,
        swatches=swatches,
        image_uri=image_uri,
    )
    caption = " — ".join(part for part in (title, year) if part)
    return html, caption


class NowPlayingMode(Mode):
    name = "now_playing"
    description = "Poster of whatever is playing in the living room."
    periodic = True
    #: Three quarters of the card is a photograph, so the worker dithers it
    #: server-side to the exact panel palette and the device just packs it.
    epd_mode = "fastest"

    async def generate(self, ctx: ModeContext) -> Optional[ContentItem]:
        cfg = ctx.settings
        if not cfg.now_playing_configured:
            return ContentItem(
                kind=ContentKind.text,
                title="Now Playing",
                text=(
                    "Set HOME_ASSISTANT_URL, HOME_ASSISTANT_TOKEN and "
                    "HOME_ASSISTANT_MEDIA_PLAYER_ENTITY to enable now playing."
                ),
            )

        playing = await home_assistant.media_player_now_playing(ctx.http, cfg)
        if playing is None:
            return None  # nothing playing / unreachable -> hold the display.

        entity = cfg.home_assistant_media_player_entity
        if _LAST_SIG.get(entity) == playing.signature:
            return None  # same thing still on -> don't re-render.

        try:
            html, caption = await build_card(ctx.http, cfg, playing)
        except Exception:
            # Hold the frame rather than blank it: TMDB or the artwork host
            # being down is not a reason to lose what is on the panel.
            logger.exception("now playing: could not build the card")
            return None

        _LAST_SIG[entity] = playing.signature
        return ContentItem(
            kind=ContentKind.html,
            title=caption or "Now Playing",
            html=html,
        )
