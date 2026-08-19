"""NASA modes: a random photograph from the archive, or the picture of the day.

Two sources, both public. The topic modes search the images.nasa.gov archive --
around 140,000 photographs, free-text searchable, needing no key -- so each mode
is the same pipeline pointed at a different query, the way the artist modes point
at different painters. The APOD mode reads Astronomy Picture of the Day, which
does want an api.nasa.gov key.

Portrait is preferred over landscape, as on a panel that is taller than it is
wide a wide photograph ends up either letterboxed or cropped to its middle third.
Neither source reports dimensions in its search results, so orientation has to be
measured from the pixels: the archive publishes a thumbnail of every asset, which
is a few kilobytes and settles the question cheaply, while APOD entries have to
be downloaded to be measured -- so those downloads are kept and reused rather
than repeated.

Everything degrades to the same text fallback the artist modes use, and all of
the network I/O happens off the device wake path.
"""

from __future__ import annotations

import asyncio
import io
import logging
import random
import re
import time
from typing import Any, Optional

from PIL import Image

from ..render.templates import render_collage_html
from . import collage
from .base import ContentItem, ContentKind, Mode, ModeContext

logger = logging.getLogger(__name__)

_SEARCH_URL = "https://images-api.nasa.gov/search"
_APOD_URL = "https://api.nasa.gov/planetary/apod"

#: Results per search page (the API's maximum).
_PAGE_SIZE = 100

#: How deep into the results to wander. Search is relevance-ranked, so page 40
#: of "Apollo program" is no longer about Apollo; ten pages is a thousand
#: photographs per topic, which is plenty of variety to draw from.
_MAX_PAGES = 10

#: How many candidates to measure per refill. Each costs one thumbnail.
_SAMPLE = 12

#: Concurrent thumbnail measurements. The asset CDN rate-limits bursts.
_MEASURE_CONCURRENCY = 4

#: APOD entries have to be downloaded whole to be measured, so far fewer. The
#: batch they are drawn from is much larger, though, and costs one request, so
#: the sample is the only thing worth economizing on.
_APOD_SAMPLE = 8

#: Long side under which a picture is not worth showing when a bigger one is on
#: offer. APOD ran at 640x480 well into the 2000s, and a quarter of the panel's
#: resolution stretched over all of it reads as soft even after dithering.
_MIN_LONG_SIDE = 900

#: Ceiling on a single downloaded image. Some archive originals are hundreds of
#: megabytes of scanned film, which is orders of magnitude past anything a
#: 1200px panel can show, and would happily exhaust a Pi's memory.
_MAX_IMAGE_BYTES = 24 * 1024 * 1024

_TIMEOUT = 30.0

#: An archive topic's size barely changes, so how many pages it has is looked up
#: at most weekly. ``{query: (fetched_at, page_count)}``, module-level because
#: the worker builds a fresh mode instance per refill.
_CACHE_TTL = 7 * 24 * 3600
_pages_cache: dict[str, tuple[float, int]] = {}
_cache_lock = asyncio.Lock()

#: Longest caption we will compose. NASA titles run to whole sentences
#: ("Apollo 11 Mission image - Astronaut Edwin Aldrin poses ...") and the
#: overlay has one line to show them in.
_TITLE_MAX = 80


def _shorten(text: str, limit: int = _TITLE_MAX) -> str:
    """Trim to ``limit`` on a word boundary, with an ellipsis if anything went."""
    text = re.sub(r"\s+", " ", text or "").strip()
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-") + "\u2026"


def _https(url: Optional[str]) -> Optional[str]:
    """Upgrade an archive URL to https.

    The search API hands out ``http://`` asset URLs and the CDN then 301s every
    one of them to ``https://``. The shared client does not follow redirects, so
    left alone each of these is not a wasted round trip but a hard failure.
    """
    if url and url.startswith("http://"):
        return "https://" + url[len("http://") :]
    return url


def _human_title(title: Optional[str]) -> Optional[str]:
    """A title worth printing, or ``None`` if it is really an asset identifier.

    Part of the archive is captioned with the filename an image was ingested
    under -- "GSFC_20170331_2017-9420_050", "ksc-81pc-137", "iss038e017409" --
    which tells a reader nothing. Callers fall back to the topic name, on the
    grounds that "Webb" beats a barcode.
    """
    text = re.sub(r"\s+", " ", title or "").strip()
    if not text or (" " not in text and any(ch.isdigit() for ch in text)):
        return None
    return text


def _year_of(date: Optional[str]) -> Optional[int]:
    """The year out of an ISO date, or ``None``."""
    match = re.match(r"(\d{4})", str(date or ""))
    return int(match.group(1)) if match else None


def _caption(title: str, year: Optional[int]) -> str:
    return f"{_shorten(title)} ({year})" if year else _shorten(title)


def _measure(data: bytes) -> Optional[tuple[int, int]]:
    """``(width, height)`` of encoded image bytes, or ``None`` if unreadable."""
    try:
        with Image.open(io.BytesIO(data)) as img:
            return img.size
    except Exception as exc:
        logger.debug("nasa: could not read image: %s", exc)
        return None


async def _download(ctx: ModeContext, url: str, cap: int = _MAX_IMAGE_BYTES) -> bytes:
    """Fetch an image, refusing to buffer more than ``cap`` bytes.

    Streamed rather than read whole so an unexpectedly enormous asset is
    abandoned partway instead of after it has already been held in memory.
    """
    chunks: list[bytes] = []
    total = 0
    async with ctx.http.stream(
        "GET", _https(url), timeout=_TIMEOUT, follow_redirects=True
    ) as resp:
        resp.raise_for_status()
        async for chunk in resp.aiter_bytes():
            total += len(chunk)
            if total > cap:
                raise ValueError(f"image exceeds {cap} bytes: {url}")
            chunks.append(chunk)
    return b"".join(chunks)


async def _in_waves(items: list, build, concurrency: int) -> list:
    """Run ``build`` over ``items`` in bounded waves, dropping the failures."""
    out = []
    for start in range(0, len(items), concurrency):
        wave = items[start : start + concurrency]
        results = await asyncio.gather(
            *(build(item) for item in wave), return_exceptions=True
        )
        for result in results:
            if isinstance(result, Exception):
                logger.debug("nasa: candidate failed: %s", result)
            elif result is not None:
                out.append(result)
    return out


def _prefer_portrait(candidates: list[dict]) -> dict:
    """Pick at random, from the portraits if this batch has any.

    Same rule as the artist modes: landscape is used only when nothing taller
    turned up, since a frame of the right shape beats a better-ranked one.
    """
    portraits = [c for c in candidates if c["height"] > c["width"]]
    return random.choice(portraits or candidates)


class NasaArchiveMode(Mode):
    """Base mode: a random photograph from images.nasa.gov, portrait-first.

    Concrete modes set ``name``, ``description``, ``topic_query`` (free text,
    matched against title, description and keywords) and ``topic_label``.
    """

    periodic = True
    #: A photograph: the server dithers it to the exact panel palette, so the
    #: device just packs it nearest-color (no second on-panel dither).
    epd_mode = "fastest"
    supports_collage = True
    credit_label = "NASA"

    #: Overridden per concrete topic mode.
    topic_query: str = "NASA"
    topic_label: str = "NASA"

    async def generate(self, ctx: ModeContext) -> Optional[ContentItem]:
        try:
            chosen = await self._choose(ctx)
            if chosen is None:
                raise ValueError("no measurable images for topic")

            url = await self._best_rendition(ctx, chosen)
            if url is None:
                raise ValueError(f"no usable rendition for {chosen['nasa_id']}")

            return ContentItem(
                kind=ContentKind.image,
                title=_caption(chosen["title"] or self.topic_label, chosen["year"]),
                image_bytes=await _download(ctx, url),
            )
        except Exception as exc:
            logger.warning("%s generation failed: %s", self.name, exc)
            return self._fallback()

    async def generate_collage(
        self, ctx: ModeContext, count: int
    ) -> Optional[ContentItem]:
        """Compose ``count`` photographs on this topic into one mosaic.

        Like the artist collages this uses both orientations, since tiles are
        cover-cropped and the full pool gives more variety.
        """
        try:
            wanted = collage.snap_count(count)
            candidates = await self._candidates(ctx)
            if len(candidates) < 3:
                raise ValueError("not enough images for a collage")

            random.shuffle(candidates)
            tiles = await collage.collect_tiles(
                candidates, wanted, lambda c: self._fetch_tile(ctx, c)
            )
            if len(tiles) < 3:
                raise ValueError("could not download enough images for a collage")
            if len(tiles) < wanted:
                logger.info(
                    "%s collage: wanted %d images, got %d",
                    self.name,
                    wanted,
                    len(tiles),
                )

            return ContentItem(
                kind=ContentKind.html,
                title=self.topic_label,
                html=render_collage_html(self.topic_label, tiles),
            )
        except Exception as exc:
            logger.warning("%s collage generation failed: %s", self.name, exc)
            return self._fallback()

    def _fallback(self) -> ContentItem:
        return ContentItem(
            kind=ContentKind.text,
            title=self.topic_label,
            text="Could not fetch a NASA image right now.",
        )

    async def _fetch_tile(self, ctx: ModeContext, candidate: dict) -> dict:
        """One collage tile, at a size worth embedding.

        Asset URLs are strictly ``.../{nasa_id}~{rendition}.jpg``, so the medium
        rendition is reached by rewriting the thumbnail's suffix -- saving a
        manifest lookup per tile. A topic whose assets lack that rendition just
        loses those tiles, which :func:`collage.collect_tiles` absorbs.
        """
        url = _rendition_from(candidate["thumb"], "medium") or candidate["thumb"]
        return await collage.fetch_tile(
            url,
            lambda target: _download(ctx, target),
            title=_shorten(candidate["title"] or self.topic_label, 60),
            year=candidate["year"],
        )

    async def _choose(self, ctx: ModeContext) -> Optional[dict]:
        """A measured, portrait-first candidate, or ``None`` if none resolved."""
        candidates = await self._candidates(ctx)
        if not candidates:
            return None

        random.shuffle(candidates)
        measured = await _in_waves(
            candidates[:_SAMPLE],
            lambda candidate: self._measure_thumb(ctx, candidate),
            _MEASURE_CONCURRENCY,
        )
        return _prefer_portrait(measured) if measured else None

    async def _measure_thumb(
        self, ctx: ModeContext, candidate: dict
    ) -> Optional[dict]:
        """Attach the asset's shape, read off its thumbnail."""
        size = _measure(await _download(ctx, candidate["thumb"]))
        if size is None:
            return None
        return {**candidate, "width": size[0], "height": size[1]}

    async def _candidates(self, ctx: ModeContext) -> list[dict]:
        """A random page of search results for this topic, parsed."""
        pages = await self._page_count(ctx)
        page = random.randint(1, max(1, pages))
        return _parse_items(await self._search(ctx, page))

    async def _search(self, ctx: ModeContext, page: int) -> dict:
        resp = await ctx.http.get(
            _SEARCH_URL,
            params={
                "q": self.topic_query,
                "media_type": "image",
                "page_size": _PAGE_SIZE,
                "page": page,
            },
            timeout=_TIMEOUT,
            follow_redirects=True,
        )
        resp.raise_for_status()
        return resp.json()

    async def _page_count(self, ctx: ModeContext) -> int:
        """How many pages this topic has, cached weekly, capped at ``_MAX_PAGES``.

        Knowing this before picking a page is what keeps the random choice from
        landing past the end of a small topic and coming back empty.
        """
        key = self.topic_query
        cached = _pages_cache.get(key)
        if cached and (time.time() - cached[0]) < _CACHE_TTL:
            return cached[1]

        async with _cache_lock:
            cached = _pages_cache.get(key)  # re-check after acquiring the lock
            if cached and (time.time() - cached[0]) < _CACHE_TTL:
                return cached[1]
            try:
                payload = await self._search(ctx, 1)
            except Exception as exc:
                if cached:
                    logger.warning("nasa: search failed (%s); reusing page count", exc)
                    return cached[1]
                raise
            total = int(
                (payload.get("collection") or {}).get("metadata", {}).get(
                    "total_hits", 0
                )
            )
            pages = max(1, min(_MAX_PAGES, -(-total // _PAGE_SIZE)))
            _pages_cache[key] = (time.time(), pages)
            logger.info(
                "nasa: %r has %d hits -> drawing from %d page(s)",
                key,
                total,
                pages,
            )
            return pages

    async def _best_rendition(self, ctx: ModeContext, chosen: dict) -> Optional[str]:
        """The rendition worth drawing, from the asset's own manifest.

        ``~large`` first: it is sized for display, where ``~orig`` is the archival
        master and can be a scan the size of a film negative. ``~orig`` is still
        the second choice, since some assets have nothing between it and a
        thumbnail, and the download is capped regardless.
        """
        try:
            resp = await ctx.http.get(
                chosen["href"], timeout=_TIMEOUT, follow_redirects=True
            )
            resp.raise_for_status()
            hrefs = _manifest_hrefs(resp.json())
        except Exception as exc:
            logger.debug("nasa: manifest fetch failed (%s); guessing", exc)
            hrefs = []

        for rendition in ("large", "orig", "medium"):
            for href in hrefs:
                if f"~{rendition}." in href:
                    return href
        # No manifest (or nothing recognizable): the naming scheme is strict
        # enough that rewriting the thumbnail's suffix is a fair guess.
        return _rendition_from(chosen["thumb"], "large")


def _rendition_from(thumb_url: str, rendition: str) -> Optional[str]:
    """Rewrite ``...~thumb.jpg`` to another rendition of the same asset."""
    if not thumb_url or "~" not in thumb_url:
        return None
    head, _, tail = thumb_url.rpartition("~")
    suffix = tail.partition(".")[2] or "jpg"
    return f"{head}~{rendition}.{suffix}"


def _manifest_hrefs(payload: Any) -> list[str]:
    """URLs out of an asset manifest, whichever shape it arrived in.

    Fetched directly, ``collection.json`` is a bare list of URLs; through the
    ``/asset/{id}`` endpoint the same data comes wrapped in a collection
    envelope. Both are accepted so the caller need not care which it hit.
    """
    if isinstance(payload, list):
        hrefs = [href for href in payload if isinstance(href, str)]
    elif isinstance(payload, dict):
        items = (payload.get("collection") or {}).get("items") or []
        hrefs = [
            str(i.get("href")) for i in items if isinstance(i, dict) and i.get("href")
        ]
    else:
        return []
    return [_https(href) for href in hrefs]


def _parse_items(payload: dict) -> list[dict]:
    """Search results -> ``[{nasa_id, title, year, thumb, href}, ...]``."""
    items = (payload.get("collection") or {}).get("items") or []
    out: list[dict] = []
    for item in items:
        data = (item.get("data") or [{}])[0]
        links = item.get("links") or []
        thumb = next(
            (link.get("href") for link in links if link.get("href")), None
        )
        if not thumb:
            continue
        out.append(
            {
                "nasa_id": data.get("nasa_id"),
                "title": _human_title(data.get("title")),
                "year": _year_of(data.get("date_created")),
                "thumb": _https(thumb),
                "href": _https(item.get("href")),
            }
        )
    return out


class ApodMode(Mode):
    """Astronomy Picture of the Day, drawn at random from the whole run.

    Asking for a single day's picture would show the same frame until midnight,
    so this pulls a batch of random past entries and picks a portrait one from
    among them. Some days APOD runs a video instead of a photograph; those are
    skipped.
    """

    name = "apod"
    description = "A random NASA Astronomy Picture of the Day (portrait-first)."
    periodic = True
    epd_mode = "fastest"
    supports_collage = True
    credit_label = "NASA APOD"

    #: How many random entries to ask for. One request, and enough of them are
    #: portrait that a sample of the batch usually contains one.
    BATCH = 25

    async def generate(self, ctx: ModeContext) -> Optional[ContentItem]:
        try:
            entries = await self._entries(ctx)
            if not entries:
                raise ValueError("no image entries in batch")

            random.shuffle(entries)
            measured = await _in_waves(
                entries[:_APOD_SAMPLE],
                lambda entry: self._measure_entry(ctx, entry),
                _MEASURE_CONCURRENCY,
            )
            if not measured:
                raise ValueError("no downloadable entries")

            # Same "prefer, don't require" rule as orientation: a small picture
            # beats no picture, but loses to any big one in the batch.
            big = [
                entry
                for entry in measured
                if max(entry["width"], entry["height"]) >= _MIN_LONG_SIDE
            ]
            chosen = _prefer_portrait(big or measured)
            return ContentItem(
                kind=ContentKind.image,
                title=self._title_of(chosen),
                # Measuring already downloaded the picture; only reach for the
                # high-resolution copy when the displayed one is too small for
                # the panel, since some of those run to tens of megabytes.
                image_bytes=await self._upgrade(ctx, chosen),
            )
        except Exception as exc:
            logger.warning("apod generation failed: %s", exc)
            return self._fallback()

    async def generate_collage(
        self, ctx: ModeContext, count: int
    ) -> Optional[ContentItem]:
        try:
            wanted = collage.snap_count(count)
            entries = await self._entries(ctx)
            if len(entries) < 3:
                raise ValueError("not enough entries for a collage")

            random.shuffle(entries)
            tiles = await collage.collect_tiles(
                entries,
                wanted,
                lambda entry: collage.fetch_tile(
                    entry["url"],
                    lambda url: _download(ctx, url),
                    title=_shorten(entry["title"], 60),
                    year=_year_of(entry.get("date")),
                ),
            )
            if len(tiles) < 3:
                raise ValueError("could not download enough entries for a collage")

            return ContentItem(
                kind=ContentKind.html,
                title="Astronomy Picture of the Day",
                html=render_collage_html("NASA APOD", tiles),
            )
        except Exception as exc:
            logger.warning("apod collage generation failed: %s", exc)
            return self._fallback()

    def _fallback(self) -> ContentItem:
        return ContentItem(
            kind=ContentKind.text,
            title="Astronomy Picture of the Day",
            text="Could not fetch the picture of the day right now.",
        )

    async def _entries(self, ctx: ModeContext) -> list[dict]:
        """A batch of random past entries, videos and blanks removed."""
        key = ctx.settings.nasa_api_key or "DEMO_KEY"
        if not ctx.settings.nasa_api_key:
            logger.info(
                "apod: NASA_API_KEY not set, using DEMO_KEY "
                "(about 30 requests an hour, shared with everyone else using it)"
            )
        resp = await ctx.http.get(
            _APOD_URL,
            params={"api_key": key, "count": self.BATCH, "thumbs": "true"},
            timeout=_TIMEOUT,
            follow_redirects=True,
        )
        resp.raise_for_status()
        payload = resp.json()
        entries = payload if isinstance(payload, list) else [payload]
        return [
            entry
            for entry in entries
            if isinstance(entry, dict)
            and entry.get("media_type") == "image"
            and entry.get("url")
        ]

    async def _measure_entry(
        self, ctx: ModeContext, entry: dict
    ) -> Optional[dict]:
        """Download the displayed picture and attach its shape and bytes."""
        data = await _download(ctx, entry["url"])
        size = _measure(data)
        if size is None:
            return None
        return {**entry, "width": size[0], "height": size[1], "data": data}

    async def _upgrade(self, ctx: ModeContext, chosen: dict) -> bytes:
        """The displayed copy, unless it is too small and a larger one exists."""
        target = max(chosen["width"], chosen["height"])
        hdurl = chosen.get("hdurl")
        if target >= 1200 or not hdurl or hdurl == chosen.get("url"):
            return chosen["data"]
        try:
            return await _download(ctx, hdurl)
        except Exception as exc:
            logger.info("apod: high-resolution copy unavailable (%s)", exc)
            return chosen["data"]

    def _title_of(self, entry: dict) -> str:
        """Caption for the frame, crediting the photographer where there is one.

        APOD runs plenty of pictures taken by people outside NASA, and the
        overlay's credit line is fixed per mode, so an entry's own copyright has
        to travel with the title or not at all.
        """
        title = _caption(str(entry.get("title") or "APOD"), _year_of(entry.get("date")))
        holder = re.sub(r"\s+", " ", str(entry.get("copyright") or "")).strip()
        return f"{title} \u00b7 {holder}" if holder else title


#: A note on the queries below: they are chosen by what the archive returns, not
#: by what reads best. Search is over titles, descriptions and keywords, and much
#: of the archive is filed under a collection name rather than a per-photograph
#: one -- "Hubble Space Telescope" returns four times as many hits as "Hubble
#: image" but four fifths of them share a handful of titles, and a good few are
#: pictures of the telescope rather than pictures taken by it. The narrower
#: queries measure better on both counts.


class NasaHubbleMode(NasaArchiveMode):
    name = "nasa_hubble"
    description = "A random Hubble Space Telescope image (portrait-first)."
    topic_query = "Hubble image"
    topic_label = "Hubble"


class NasaWebbMode(NasaArchiveMode):
    name = "nasa_webb"
    description = "A random James Webb Space Telescope image (portrait-first)."
    topic_query = "James Webb Space Telescope"
    topic_label = "Webb"


class NasaApolloMode(NasaArchiveMode):
    name = "nasa_apollo"
    description = "A random photograph from the Apollo programme (portrait-first)."
    topic_query = "Apollo lunar surface"
    topic_label = "Apollo"


class NasaEarthMode(NasaArchiveMode):
    name = "nasa_earth"
    description = "A random photograph of Earth from orbit (portrait-first)."
    topic_query = "Earth from space"
    topic_label = "Earth"


class NasaLaunchMode(NasaArchiveMode):
    name = "nasa_launch"
    description = "A random rocket launch photograph (portrait-first)."
    topic_query = "rocket launch"
    topic_label = "Launches"
