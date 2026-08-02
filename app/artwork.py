"""Album cover resolution for the turntable mode.

Shazam hands us an Apple ``mzstatic`` thumbnail (400x400 in the sensor, whose
master often caps around 600x600). That is plenty for the M5's 400x600 panel but
soft on the E1004's 1200x1600. This module resolves the best cover available,
preferring a scan of the physical sleeve -- for a record player that is the
honest picture, not merely the biggest one.

Provider chain (the first candidate meeting the panel's target wins):

1. Cover Art Archive, located via a MusicBrainz release-group search. Real
   sleeve scans, no API key. Preferred outright rather than on resolution.
2. The Apple ``artwork_url`` Shazam already gave us, with its trailing size
   segment rewritten upward. Free: no lookup, we already hold the URL.
3. Deezer's ``cover_xl`` (1000x1000), no API key. Its fuzzy search can land on a
   different edition ("Special Edition" reissues), so it sits last.

Everything fails open: when no provider meets the target we return the largest
candidate fetched (worst case, Shazam's original thumbnail), so a frame is still
drawn. All of this runs in the background pre-render worker, never on the device
wake path.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import time
from typing import Any, Optional

import httpx
from PIL import Image

from .home_assistant import TurntableTrack

logger = logging.getLogger(__name__)

_MUSICBRAINZ_URL = "https://musicbrainz.org/ws/2/release-group"
_COVERART_URL = "https://coverartarchive.org/release-group"
_DEEZER_URL = "https://api.deezer.com/search/album"

#: MusicBrainz asks for a descriptive User-Agent identifying the application.
MB_USER_AGENT = "m5color-trmnl/0.1 (e-paper turntable display)"

#: MusicBrainz documents ~1 request/second per client, but answers 503 well
#: inside that when it is busy, so the spacing is deliberately unhurried. Every
#: caller here is a background job -- a pre-render or a shelf lookup -- and none
#: of them is on a path anyone is waiting on.
_MB_MIN_INTERVAL_SECONDS = 1.5

_LOOKUP_TIMEOUT_SECONDS = 15.0
_DOWNLOAD_TIMEOUT_SECONDS = 25.0

#: Covers effectively never change, so cache generously. A record side is
#: re-recognized every few minutes, and albums come back around for years.
_CACHE_TTL_SECONDS = 24 * 60 * 60
_MAX_CACHE_ENTRIES = 64

#: Sentinel distinguishing "cached as None" from "not cached".
_MISS = object()

#: Resolved cover bytes, keyed by artist|album|target.
_cover_cache: dict[str, tuple[float, Optional[bytes]]] = {}
#: MusicBrainz release-group id per artist|album. A cached ``None`` is the
#: negative marker: we already searched and there is nothing to find, so a
#: repeat spin of that record never re-runs the search.
_mbid_cache: dict[str, tuple[float, Optional[str]]] = {}

_mb_lock = asyncio.Lock()
_mb_last_request = 0.0


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #
def _cache_get(cache: dict, key: str) -> Any:
    entry = cache.get(key)
    if entry is None:
        return _MISS
    expires_at, value = entry
    if time.time() >= expires_at:
        cache.pop(key, None)
        return _MISS
    return value


def _cache_put(cache: dict, key: str, value: Any) -> None:
    if len(cache) >= _MAX_CACHE_ENTRIES:
        # Cheap bound: drop whatever expires soonest.
        oldest = min(cache, key=lambda k: cache[k][0])
        cache.pop(oldest, None)
    cache[key] = (time.time() + _CACHE_TTL_SECONDS, value)


def image_min_side(data: bytes) -> int:
    """Shortest side of an encoded image in px, or 0 if it will not decode.

    Sleeve scans are rarely perfectly square (1425x1416 is typical), so the
    shortest side is the honest measure of whether a candidate is big enough.
    """
    try:
        with Image.open(io.BytesIO(data)) as img:
            return min(img.size)
    except Exception:
        return 0


def target_px_for(device_size: tuple[int, int]) -> int:
    """Cover pixel target for a panel; the card draws it ~85% of frame width."""
    return max(int(max(device_size[0], 1) * 0.85), 1)


#: Trailing mzstatic size directive, e.g. ``/400x400cc.jpg`` or ``/600x600bb.jpg``.
_MZSTATIC_SIZE_RE = re.compile(r"/\d+x\d+(?:[a-z]{2}|-\d+)?\.(?:jpg|jpeg|png)$", re.I)


def apple_url_at(url: str, size: int) -> str:
    """Rewrite an mzstatic URL's size segment to request a larger rendition.

    Apple's CDN resizes on demand and clamps to the master, so asking for more
    than exists is safe -- it just returns the master. Non-mzstatic URLs (any
    shape we do not recognize) are passed through untouched.
    """
    if not _MZSTATIC_SIZE_RE.search(url):
        return url
    return _MZSTATIC_SIZE_RE.sub(f"/{size}x{size}bb.jpg", url)


def _lucene_escape(value: str) -> str:
    """Quote-safe value for a MusicBrainz/Deezer field query."""
    return value.replace('"', " ").replace("\\", " ").strip()


async def http_get(
    http: httpx.AsyncClient,
    url: str,
    *,
    params: Optional[dict] = None,
    headers: Optional[dict] = None,
    timeout: float = _LOOKUP_TIMEOUT_SECONDS,
) -> Optional[httpx.Response]:
    """GET with redirects followed, returning ``None`` on any failure.

    ``follow_redirects`` matters here: the shared client leaves httpx's default
    (off), and Cover Art Archive 307-redirects every image to archive.org.
    """
    try:
        resp = await http.get(
            url,
            params=params,
            headers=headers,
            timeout=timeout,
            follow_redirects=True,
        )
        resp.raise_for_status()
        return resp
    except httpx.HTTPStatusError as exc:
        # A 404 from the Cover Art Archive just means nobody has uploaded a
        # sleeve for that release group -- routine, not a fault.
        level = (
            logging.DEBUG if exc.response.status_code == 404 else logging.WARNING
        )
        logger.log(level, "lookup failed (%s): %s", url, exc)
        return None
    except Exception as exc:
        logger.warning("lookup failed (%s): %s", url, exc)
        return None


async def mb_throttle() -> None:
    """Wait until the next MusicBrainz request is allowed.

    One limiter for the whole process: the shelf catalogue searches the same API
    as the cover lookup, and MusicBrainz counts requests per client, not per
    module. Callers hold no lock afterwards, so this paces requests rather than
    serializing them end to end.
    """
    global _mb_last_request
    async with _mb_lock:
        wait = _MB_MIN_INTERVAL_SECONDS - (time.monotonic() - _mb_last_request)
        if wait > 0:
            await asyncio.sleep(wait)
        _mb_last_request = time.monotonic()


# --------------------------------------------------------------------------- #
# Providers
# --------------------------------------------------------------------------- #
async def _musicbrainz_release_group(
    http: httpx.AsyncClient, artist: str, album: str
) -> Optional[str]:
    """Release-group MBID for an artist+album, or ``None`` (cached either way)."""
    key = f"{artist.lower()}|{album.lower()}"
    cached = _cache_get(_mbid_cache, key)
    if cached is not _MISS:
        return cached

    await mb_throttle()

    query = f'artist:"{_lucene_escape(artist)}" AND releasegroup:"{_lucene_escape(album)}"'
    resp = await http_get(
        http,
        _MUSICBRAINZ_URL,
        params={"query": query, "fmt": "json", "limit": 1},
        headers={"User-Agent": MB_USER_AGENT},
    )

    mbid: Optional[str] = None
    if resp is not None:
        try:
            groups = resp.json().get("release-groups") or []
            if groups:
                mbid = groups[0].get("id")
        except Exception as exc:
            logger.warning("musicbrainz parse failed: %s", exc)

    # Cache misses too: that is the negative marker.
    _cache_put(_mbid_cache, key, mbid)
    return mbid


async def caa_front(
    http: httpx.AsyncClient, mbid: str, target_px: int
) -> Optional[bytes]:
    """Front cover scan for a known release-group MBID, or ``None``.

    Split out from the search path so callers that already hold an MBID -- the
    shelf, whose records are added by picking a specific release group -- can
    fetch the sleeve without spending a MusicBrainz search on it.
    """
    # CAA publishes fixed thumbnail renditions; pick the smallest that covers
    # the panel, then fall back to the full-size original.
    if target_px <= 250:
        variants = ["front-250"]
    elif target_px <= 500:
        variants = ["front-500"]
    else:
        variants = ["front-1200"]
    variants.append("front")

    best: Optional[bytes] = None
    best_px = 0
    for variant in variants:
        resp = await http_get(
            http,
            f"{_COVERART_URL}/{mbid}/{variant}",
            timeout=_DOWNLOAD_TIMEOUT_SECONDS,
        )
        if resp is None or not resp.content:
            continue
        px = image_min_side(resp.content)
        if px > best_px:
            best, best_px = resp.content, px
        if px >= target_px:
            break
        # The rendition names cap the *longest* side, and sleeve scans are
        # rarely square (1425x1416 is typical), so "front-500" can measure just
        # under 500 on its short edge. Falling through to the original keeps a
        # real scan in play instead of dropping to another provider's art.
    return best


async def _caa_cover(
    http: httpx.AsyncClient, artist: str, album: str, target_px: int
) -> Optional[bytes]:
    """Front cover scan from the Cover Art Archive, or ``None``."""
    mbid = await _musicbrainz_release_group(http, artist, album)
    if not mbid:
        return None
    return await caa_front(http, mbid, target_px)


async def _apple_cover(
    http: httpx.AsyncClient, artwork_url: str, target_px: int
) -> Optional[bytes]:
    """Shazam's own Apple artwork, upsized as far as the master allows."""
    resp = await http_get(
        http,
        apple_url_at(artwork_url, target_px),
        timeout=_DOWNLOAD_TIMEOUT_SECONDS,
    )
    return resp.content if resp is not None else None


async def _deezer_cover(
    http: httpx.AsyncClient, artist: str, album: str
) -> Optional[bytes]:
    """Deezer's 1000x1000 ``cover_xl`` for an artist+album, or ``None``."""
    query = f'artist:"{_lucene_escape(artist)}" album:"{_lucene_escape(album)}"'
    resp = await http_get(http, _DEEZER_URL, params={"q": query, "limit": 1})
    if resp is None:
        return None
    try:
        entries = resp.json().get("data") or []
        cover = entries[0].get("cover_xl") if entries else None
    except Exception as exc:
        logger.warning("deezer parse failed: %s", exc)
        return None
    if not cover:
        return None

    art = await http_get(http, cover, timeout=_DOWNLOAD_TIMEOUT_SECONDS)
    return art.content if art is not None else None


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #
async def resolve_cover(
    http: httpx.AsyncClient,
    track: TurntableTrack,
    target_px: int,
    *,
    allow_lookup: bool = True,
) -> Optional[bytes]:
    """Best available cover art for ``track``, or ``None`` if there is none.

    Tries Cover Art Archive, then Apple, then Deezer, stopping at the first
    candidate whose shortest side reaches ``target_px``. If none does, the
    largest candidate fetched is returned rather than failing the frame. Results
    are cached per artist+album+target, so a record side that re-recognizes
    every few minutes costs one lookup, not one per wake.

    ``allow_lookup=False`` (``TURNTABLE_COVER_LOOKUP=false``) restricts this to
    the Apple artwork Shazam supplied, making no third-party requests.
    """
    cache_key = "|".join(
        [
            (track.artist or "").lower(),
            (track.album or "").lower(),
            (track.artwork_url or "").lower(),
            str(target_px),
        ]
    )
    cached = _cache_get(_cover_cache, cache_key)
    if cached is not _MISS:
        return cached

    best: Optional[bytes] = None
    best_px = 0

    def consider(data: Optional[bytes]) -> bool:
        """Track the largest candidate; True once one reaches the target."""
        nonlocal best, best_px
        if not data:
            return False
        px = image_min_side(data)
        if px > best_px:
            best, best_px = data, px
        return px >= target_px

    can_search = allow_lookup and bool(track.artist and track.album)

    # 1. The physical sleeve, preferred outright.
    if can_search:
        if consider(await _caa_cover(http, track.artist, track.album, target_px)):
            logger.info(
                "turntable cover: Cover Art Archive scan (%dpx) for %s - %s",
                best_px,
                track.artist,
                track.album,
            )
            _cache_put(_cover_cache, cache_key, best)
            return best

    # 2. Shazam's Apple art, free (no lookup needed).
    if track.artwork_url:
        if consider(await _apple_cover(http, track.artwork_url, target_px)):
            logger.info("turntable cover: Apple artwork (%dpx)", best_px)
            _cache_put(_cover_cache, cache_key, best)
            return best

    # 3. Deezer, last because its fuzzy search can pick another edition.
    if can_search:
        if consider(await _deezer_cover(http, track.artist, track.album)):
            logger.info("turntable cover: Deezer cover_xl (%dpx)", best_px)
            _cache_put(_cover_cache, cache_key, best)
            return best

    if best is not None:
        logger.info(
            "turntable cover: no provider reached %dpx; using best found (%dpx)",
            target_px,
            best_px,
        )
    _cache_put(_cover_cache, cache_key, best)
    return best
