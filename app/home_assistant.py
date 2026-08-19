"""Home Assistant lookups: presence gate, media_player, turntable track.

Used by the status decision path to decide whether anyone is home, and by the
``now_playing`` / ``turntable`` modes to learn what is currently playing.
Everything here fails open: any missing config, timeout, or HTTP error yields
``None`` ("unknown"), and the caller treats unknown as "do not gate" / "hold the
display" so HA downtime can never freeze or blank the panel.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Optional
from urllib.parse import urlparse

import httpx

from .config import Settings

logger = logging.getLogger(__name__)

#: Keep the device wake path fast: HA is on the LAN, so this is plenty.
_TIMEOUT_SECONDS = 3.0

#: media_player states that mean something is on-screen and worth a poster.
_ACTIVE_STATES = {"playing", "paused", "buffering", "on"}

#: A little longer than presence: we are downloading the actual artwork.
_POSTER_TIMEOUT_SECONDS = 20.0

#: Placeholder values HA / shazam2mqtt use for "no data" (the bridge really does
#: publish the literal string "Unknown", e.g. on apple_music_url).
_EMPTY_VALUES = {"", "unknown", "unavailable", "none", "null", "n/a", "-"}


def _clean(value: Any) -> Optional[str]:
    """Normalize an HA attribute into a real string, or ``None`` if empty.

    Lists are joined rather than stringified: the bridge publishes ``genres`` as
    a JSON array (``["Rock"]``), which ``str()`` would render as ``['Rock']``.
    """
    if value is None:
        return None
    if isinstance(value, (list, tuple, set)):
        parts = [part for part in (_clean(item) for item in value) if part]
        return ", ".join(parts) or None
    text = str(value).strip()
    return None if text.lower() in _EMPTY_VALUES else text


def _meta_get(metadata: Any, *names: str) -> Optional[str]:
    """Case-insensitive lookup in the Shazam ``metadata`` attribute dict."""
    if not isinstance(metadata, dict):
        return None
    lowered = {str(key).strip().lower(): value for key, value in metadata.items()}
    for name in names:
        found = _clean(lowered.get(name.lower()))
        if found:
            return found
    return None


def _year_from(value: Optional[str]) -> Optional[str]:
    """First 4-digit year in a release string (``'1959'``, ``'1959-08-17'``)."""
    if not value:
        return None
    match = re.search(r"(\d{4})", value)
    return match.group(1) if match else None


@dataclass
class TurntableTrack:
    """A track recognized from the turntable by shazam2mqtt."""

    title: str
    artist: Optional[str] = None
    album: Optional[str] = None
    year: Optional[str] = None
    label: Optional[str] = None
    genre: Optional[str] = None
    #: Shazam's own cover art (Apple ``mzstatic``); the starting point for
    #: :func:`app.artwork.resolve_cover`, not necessarily the art we display.
    artwork_url: Optional[str] = None
    #: How many times Shazam corroborated this match, as reported by the bridge.
    confidence: Optional[int] = None

    @property
    def signature(self) -> str:
        """Stable identity of the recognized track, for render dedupe."""
        return "|".join(
            part for part in (self.artist, self.title, self.album) if part
        )


def _confidence_of(attrs: dict) -> Optional[int]:
    """The bridge's corroboration count, or ``None`` when absent/unparseable."""
    try:
        return int(float(str(attrs.get("confidence"))))
    except (TypeError, ValueError):
        return None


def track_from_attributes(
    attrs: dict,
    *,
    state: Optional[str] = None,
    min_confidence: int = 0,
) -> Optional[TurntableTrack]:
    """Build a :class:`TurntableTrack` from the bridge's attribute payload.

    Shared by both ingest transports: Home Assistant exposes this dict as the
    ``now_playing`` sensor's attributes, and the MQTT bridge publishes the very
    same JSON on ``<base>/now_playing/attributes``. ``state`` is the companion
    ``"Title — Artist"`` string, used only to recover a title when the
    attributes somehow lack one.

    Returns ``None`` when nothing is recognized or the match is below
    ``min_confidence`` (Shazam counts corroborating matches; a low count is
    likely a misfire).
    """
    confidence = _confidence_of(attrs)
    if min_confidence > 0 and (confidence or 0) < min_confidence:
        return None

    title = _clean(attrs.get("title"))
    artist = _clean(attrs.get("artist"))
    if not title:
        if not state:
            return None
        # The bridge formats the state as "Title — Artist" (em dash).
        parts = re.split(r"\s+[—–-]\s+", state, maxsplit=1)
        title = parts[0].strip() or state
        if not artist and len(parts) == 2:
            artist = parts[1].strip()
    if not title:
        return None

    metadata = attrs.get("metadata")
    return TurntableTrack(
        title=title,
        artist=artist,
        album=_meta_get(metadata, "album"),
        year=_year_from(_meta_get(metadata, "released", "release date", "year")),
        label=_meta_get(metadata, "label"),
        genre=_clean(attrs.get("genres")),
        artwork_url=_clean(attrs.get("artwork_url")),
        confidence=confidence,
    )


async def anyone_home(http: httpx.AsyncClient, settings: Settings) -> Optional[bool]:
    """Return whether at least one presence entity is home.

    ``True``  -> at least one entity reports ``state == "home"``.
    ``False`` -> all entities were reachable and none are home.
    ``None``  -> unconfigured / unreachable / error (caller does not gate).
    """
    if not settings.presence_gating_configured:
        return None

    base = settings.home_assistant_url.rstrip("/")
    headers = {"Authorization": f"Bearer {settings.home_assistant_token}"}

    saw_any = False
    for entity_id in settings.presence_entities:
        try:
            resp = await http.get(
                f"{base}/api/states/{entity_id}",
                headers=headers,
                timeout=_TIMEOUT_SECONDS,
            )
            resp.raise_for_status()
            state = str(resp.json().get("state", "")).lower()
        except Exception as exc:
            # Fail open: if we cannot read HA reliably, do not gate the display.
            logger.warning("presence check failed for %s: %s", entity_id, exc)
            return None
        saw_any = True
        if state == "home":
            return True

    return False if saw_any else None


def _poster_signature(attrs: dict) -> str:
    """Stable identity for the currently-playing media (for dedupe).

    Prefers a content id; falls back to a join of human-readable fields, then
    to the artwork path (sans cache-busting query) as a last resort.
    """
    cid = attrs.get("media_content_id")
    if cid:
        return str(cid)
    parts = [
        attrs.get("media_title"),
        attrs.get("media_series_title"),
        attrs.get("media_season"),
        attrs.get("media_episode"),
        attrs.get("media_artist"),
        attrs.get("media_album_name"),
    ]
    sig = "|".join(str(p) for p in parts if p)
    if sig:
        return sig
    return urlparse(str(attrs.get("entity_picture", ""))).path


#: ``media_content_type`` values, grouped by which catalogue could identify
#: them. Integrations differ on singular/plural and on how much they bother
#: setting, so this is a hint rather than the decision -- see :meth:`kind`.
_MOVIE_TYPES = {"movie", "video"}
_TV_TYPES = {"tvshow", "tvshows", "episode", "season", "series"}
_MUSIC_TYPES = {"music", "track", "album", "artist", "playlist"}


@dataclass
class NowPlaying:
    """Whatever a media_player says is on, as it reports it.

    Deliberately raw: this is Home Assistant's account of things, which for a
    film is a title and a small thumbnail. Turning that into a director and a
    cast is :mod:`app.tmdb`'s job.
    """

    title: str
    signature: str
    content_type: Optional[str] = None
    series: Optional[str] = None
    season: Optional[str] = None
    episode: Optional[str] = None
    artist: Optional[str] = None
    album: Optional[str] = None
    year: Optional[str] = None
    app: Optional[str] = None
    #: ``entity_picture``: relative to Home Assistant, or an absolute URL.
    picture: Optional[str] = None

    @property
    def kind(self) -> str:
        """``"movie"``, ``"tv"``, ``"music"`` or ``"other"``.

        The reported content type is trusted when it says anything useful.
        Otherwise the fields present give it away: a series title means
        television, an artist or album means music.
        """
        declared = (self.content_type or "").strip().lower()
        if declared in _TV_TYPES or self.series:
            return "tv"
        if declared in _MUSIC_TYPES or self.artist or self.album:
            return "music"
        if declared in _MOVIE_TYPES:
            return "movie"
        return "other"

    @property
    def lookup(self) -> Optional[str]:
        """Which TMDB catalogue could identify this, or ``None`` to not ask.

        Untyped content is worth a film lookup: plenty of players report only a
        title, and TMDB either recognizes it or does not -- the search gate
        rejects what does not match, so a guess costs one request.
        """
        kind = self.kind
        if kind in ("movie", "tv"):
            return kind
        return "movie" if kind == "other" else None


async def media_player_now_playing(
    http: httpx.AsyncClient, settings: Settings
) -> Optional[NowPlaying]:
    """What the configured media_player is showing, or ``None``.

    ``None`` -- meaning "hold the current frame" -- covers every way this can
    come up empty: unconfigured, unreachable, idle, or playing something with no
    title at all.
    """
    if not settings.now_playing_configured:
        return None

    base = settings.home_assistant_url.rstrip("/")
    headers = {"Authorization": f"Bearer {settings.home_assistant_token}"}
    entity_id = settings.home_assistant_media_player_entity

    payload = await _fetch_state(http, base, headers, entity_id)
    if payload is None:
        return None

    if str(payload.get("state", "")).lower() not in _ACTIVE_STATES:
        return None

    attrs = payload.get("attributes", {}) or {}
    series = _clean(attrs.get("media_series_title"))
    title = _clean(attrs.get("media_title")) or series
    if not title:
        return None

    return NowPlaying(
        title=title,
        signature=_poster_signature(attrs),
        content_type=_clean(attrs.get("media_content_type")),
        series=series,
        season=_clean(attrs.get("media_season")),
        episode=_clean(attrs.get("media_episode")),
        artist=_clean(attrs.get("media_artist")),
        album=_clean(attrs.get("media_album_name")),
        year=_year_from(_clean(attrs.get("media_year"))),
        app=_clean(attrs.get("app_name")),
        picture=_clean(attrs.get("entity_picture")),
    )


async def media_player_signature(
    http: httpx.AsyncClient, settings: Settings
) -> Optional[str]:
    """Just the identity of what is playing, for the watcher's change check.

    Same read as :func:`media_player_now_playing`, named for what the caller
    wants: one definition of "a new item" shared by the watcher and the mode, so
    they can never disagree about whether the frame needs rebuilding.
    """
    playing = await media_player_now_playing(http, settings)
    return playing.signature if playing else None


async def download_art(
    http: httpx.AsyncClient,
    url: str,
    *,
    base: str,
    headers: Optional[dict] = None,
) -> Optional[bytes]:
    """Download artwork, sending the HA bearer only to same-host URLs.

    Relative paths are resolved against the HA base. Absolute external URLs
    (TMDB posters, Apple ``mzstatic`` covers) must never receive our token, so
    the auth header is dropped for them. Returns ``None`` on any error.
    """
    if url.startswith("http://") or url.startswith("https://"):
        art_url = url
        same_host = urlparse(url).netloc == urlparse(base).netloc
    else:
        art_url = f"{base}/{url.lstrip('/')}"
        same_host = True

    try:
        resp = await http.get(
            art_url,
            headers=headers if same_host else None,
            timeout=_POSTER_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        return resp.content
    except Exception as exc:
        logger.warning("artwork fetch failed (%s): %s", art_url, exc)
        return None


async def _fetch_state(
    http: httpx.AsyncClient, base: str, headers: dict, entity_id: str
) -> Optional[dict]:
    """GET one HA entity state, or ``None`` when it cannot be read."""
    try:
        resp = await http.get(
            f"{base}/api/states/{entity_id}",
            headers=headers,
            timeout=_TIMEOUT_SECONDS,
        )
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        logger.warning("state fetch failed for %s: %s", entity_id, exc)
        return None


async def turntable_now_playing(
    http: httpx.AsyncClient, settings: Settings
) -> Optional[TurntableTrack]:
    """The track currently recognized from the turntable, or ``None``.

    Reads the shazam2mqtt ``now_playing`` sensor (title / artist / artwork_url /
    genres, plus a nested ``metadata`` dict carrying Album / Label / Released).
    Returns ``None`` -- meaning "hold the current frame" -- when unconfigured,
    when HA is unreachable, when no record is spinning, or when the match is
    below ``turntable_min_confidence``.
    """
    if not settings.turntable_configured:
        return None

    base = settings.home_assistant_url.rstrip("/")
    headers = {"Authorization": f"Bearer {settings.home_assistant_token}"}

    # Playing gate. The dedicated status sensor is the reliable signal (the
    # now_playing sensor keeps showing the last match after a side ends). If it
    # is not configured or unreadable, fall back to the now_playing state below.
    if settings.turntable_status_entity:
        status = await _fetch_state(
            http, base, headers, settings.turntable_status_entity
        )
        if status is not None:
            if str(status.get("state", "")).strip().lower() != "playing":
                return None

    payload = await _fetch_state(http, base, headers, settings.turntable_entity)
    if payload is None:
        return None

    state = _clean(payload.get("state"))
    if state is None:
        return None  # nothing recognized (idle / unknown / unavailable)

    return track_from_attributes(
        payload.get("attributes", {}) or {},
        state=state,
        min_confidence=settings.turntable_min_confidence,
    )
