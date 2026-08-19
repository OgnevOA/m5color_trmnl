"""Building collage tiles, shared by every mode that composes a mosaic.

The awkward part of a collage is not the layout, it is getting the pictures at
all. Every source this talks to (``upload.wikimedia.org``, NASA's asset CDN)
rate-limits bursts, so asking for nine images at once reliably returns four --
which is how a "9-work" collage used to come back visibly short. Downloads
therefore run in small waves, failures are tolerated rather than fatal, and the
pool keeps being drawn from until enough tiles succeed.

Successful downloads are cached for the process's lifetime: the same picture
often turns up in a later collage, and a cache hit skips the network entirely.
"""

from __future__ import annotations

import asyncio
import base64
import io
import logging
from collections import OrderedDict
from typing import Awaitable, Callable, Optional

from PIL import Image

logger = logging.getLogger(__name__)

#: Supported works-per-collage presets (each maps to a dedicated mosaic layout
#: in the template) and the default. The canonical list: the Telegram menu, the
#: UI API and the settings column all offer exactly these.
COUNTS: tuple[int, ...] = (4, 6, 9)
COUNT_DEFAULT: int = 6

#: Max long-side (px) for a tile image before base64-embedding. Kept small so
#: the composed HTML (several images inline) stays a sane size; tiles are shown
#: at a fraction of the panel anyway.
TILE_PX = 700

#: How many tiles to download at once. Small on purpose -- see the module note.
CONCURRENCY = 4

#: LRU of already-downloaded tiles, keyed by the (stable) source URL ->
#: ``(data_uri, width, height)``. Bounded so memory stays sane; content is
#: immutable so no TTL. Module-level because the worker creates a fresh mode
#: instance per refill.
_CACHE_MAX = 250
_cache: "OrderedDict[str, tuple[str, int, int]]" = OrderedDict()


def snap_count(count: int) -> int:
    """Clamp ``count`` to [3, 9] and snap it to the nearest supported preset."""
    try:
        value = int(count)
    except (TypeError, ValueError):
        return COUNT_DEFAULT
    value = max(3, min(9, value))
    return min(COUNTS, key=lambda preset: (abs(preset - value), preset))


def tile_data_uri(data: bytes, max_px: int = TILE_PX) -> tuple[str, int, int]:
    """Downscale image bytes and return ``(jpeg_data_uri, width, height)``.

    JPEG (not PNG) keeps the embedded data URI small for continuous-tone
    pictures; the dimensions let the mosaic place each one by orientation.
    """
    img = Image.open(io.BytesIO(data)).convert("RGB")
    img.thumbnail((max_px, max_px), Image.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=82, optimize=True)
    encoded = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}", img.width, img.height


async def fetch_tile(
    url: str,
    download: Callable[[str], Awaitable[bytes]],
    *,
    title: Optional[str] = None,
    year: Optional[int] = None,
) -> dict:
    """One tile for ``url``, reusing a cached download when we have one.

    ``download`` fetches the bytes; each source passes its own, since they
    differ on headers (Wikimedia's robot policy needs a browser User-Agent) and
    on timeouts.
    """
    cached = _cache.get(url)
    if cached is not None:
        _cache.move_to_end(url)  # mark most-recently-used
    else:
        cached = tile_data_uri(await download(url))
        _cache[url] = cached
        while len(_cache) > _CACHE_MAX:
            _cache.popitem(last=False)  # evict least-recently-used
    uri, width, height = cached
    return {"uri": uri, "title": title, "year": year, "width": width, "height": height}


async def collect_tiles(
    candidates: list[dict],
    need: int,
    build: Callable[[dict], Awaitable[dict]],
) -> list[dict]:
    """Turn candidates into up to ``need`` tiles, tolerating failures.

    ``build`` makes one tile from one candidate (normally a thin wrapper around
    :func:`fetch_tile`). Candidates are consumed in waves until enough tiles
    succeed or the pool runs out, so a handful of rate-limited downloads costs
    the collage a retry rather than a picture.
    """
    tiles: list[dict] = []
    index = 0
    while len(tiles) < need and index < len(candidates):
        wave = candidates[index : index + CONCURRENCY]
        index += CONCURRENCY
        results = await asyncio.gather(
            *(build(candidate) for candidate in wave), return_exceptions=True
        )
        for result in results:
            if isinstance(result, dict):
                tiles.append(result)
            else:
                logger.debug("collage tile fetch failed: %s", result)
    return tiles[:need]
