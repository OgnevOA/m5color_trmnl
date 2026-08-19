"""TMDB lookups for the Now Playing card.

A media_player tells us little more than a title and a thumbnail: Plex hands
over a 300px poster, Jellyfin something else again, and neither says who
directed the thing. TMDB turns that title into what the card actually needs --
the year, the director, the writers, the billed cast, and artwork big enough for
a 1200px panel.

Two requests per title: a search, then a details call with ``credits`` appended.
Results are cached for half a day, which matters because the watcher asks who is
playing every 20 seconds and the answer is the same film for two hours.

Everything fails soft. No key, no match, TMDB down, a title the player mangled
-- all return ``None``, and the card falls back to the media_player's own
metadata. Nothing here is ever on the device wake path.
"""

from __future__ import annotations

import difflib
import logging
import re
import time
from dataclasses import dataclass
from typing import Any, Optional

import httpx

logger = logging.getLogger(__name__)

_API_BASE = "https://api.themoviedb.org/3"

#: Images come from a separate CDN that takes no key. ``original`` is the
#: uncapped rendition: a 1200px square crop wants a 2160px backdrop or a 2000px
#: poster behind it, and the sized renditions (w1280 and down) would be upscaled.
_IMAGE_BASE = "https://image.tmdb.org/t/p/original"

_TIMEOUT_SECONDS = 10.0
_IMAGE_TIMEOUT_SECONDS = 25.0

#: Films do not change, and the same one plays for hours.
_CACHE_TTL_SECONDS = 12 * 60 * 60
_MAX_CACHE_ENTRIES = 64

#: How much of the cast the card credits.
_CAST_LIMIT = 4

#: Crew jobs that count as having written it, in the order TMDB tends to list
#: them. "Screenplay" and "Story" are separate credits on the same film.
_WRITING_JOBS = ("Screenplay", "Writer", "Story", "Author")

#: Sentinel distinguishing "cached as None" from "not cached".
_MISS = object()

_cache: dict[str, tuple[float, Any]] = {}

_PUNCT = re.compile(r"[^\w\s]+", re.UNICODE)
_SPACE = re.compile(r"\s+")

#: A trailing year as media players and file names bracket it: "Pulp Fiction
#: (1994)". Stripped before searching, then used to disambiguate remakes.
#: Deliberately requires the brackets -- a bare trailing number is at least as
#: likely to be part of the name ("Blade Runner 2049", "Apollo 13").
_TRAILING_YEAR = re.compile(r"\s*[(\[]\s*((?:19|20)\d{2})\s*[)\]]\s*$")

#: What introduces a subtitle. TMDB routinely carries one the player does not
#: ("Léon" is filed as "Léon: The Professional"), so a hit may extend the name
#: asked for -- but only past one of these. A bare extra word makes a different
#: film: "Doom" must not answer with "Doom Eternal", whose cast is nobody's.
_SUBTITLE = re.compile(r"\s*[:\u2013\u2014]\s*|\s+-\s+")


@dataclass
class Title:
    """What TMDB knows about whatever is on screen."""

    title: str
    year: Optional[str] = None
    directors: tuple[str, ...] = ()
    writers: tuple[str, ...] = ()
    cast: tuple[str, ...] = ()
    #: Episode line for television ("S2 E5 · The Ledge"), else ``None``.
    subtitle: Optional[str] = None
    #: Full CDN URL of the artwork to show, or ``None`` if the entry has none.
    image_url: Optional[str] = None


# --------------------------------------------------------------------------- #
# Cache
# --------------------------------------------------------------------------- #
def _cache_get(key: str) -> Any:
    entry = _cache.get(key)
    if entry is None:
        return _MISS
    expires_at, value = entry
    if time.time() >= expires_at:
        _cache.pop(key, None)
        return _MISS
    return value


def _cache_put(key: str, value: Any) -> None:
    if len(_cache) >= _MAX_CACHE_ENTRIES:
        oldest = min(_cache, key=lambda k: _cache[k][0])
        _cache.pop(oldest, None)
    _cache[key] = (time.time() + _CACHE_TTL_SECONDS, value)


# --------------------------------------------------------------------------- #
# Title handling
# --------------------------------------------------------------------------- #
def normalize(text: Optional[str]) -> str:
    """Casefold and strip punctuation, for comparison only."""
    if not text:
        return ""
    return _SPACE.sub(" ", _PUNCT.sub(" ", text.casefold())).strip()


def split_year(title: str) -> tuple[str, Optional[str]]:
    """Pull a trailing year off a title: ``"Pulp Fiction (1994)"``.

    Players that build their title from a file name carry the year inside it,
    which would otherwise be searched for as part of the name.
    """
    match = _TRAILING_YEAR.search(title)
    if not match:
        return title.strip(), None
    return title[: match.start()].strip(), match.group(1)


def _exact(found: str, wanted: str) -> bool:
    """Whether a hit is the requested title, give or take punctuation."""
    return bool(normalize(found)) and normalize(found) == normalize(wanted)


def _plausible(found: str, wanted: str) -> bool:
    """Whether a hit can be the requested title when no exact one exists.

    A wrong answer here is not cosmetic: it captions the screen with another
    film's director and cast. So a hit may only drop a subtitle TMDB carries and
    the player does not ("Léon" for "Léon: The Professional"), or differ by a
    typo. Anything that merely starts the same is a sequel.
    """
    a, b = normalize(found), normalize(wanted)
    if not a or not b:
        return False
    if a == b:
        return True
    # Compare stems, so the extension has to sit past a real separator.
    if normalize(_SUBTITLE.split(found, maxsplit=1)[0]) == b:
        return True
    if normalize(_SUBTITLE.split(wanted, maxsplit=1)[0]) == a:
        return True
    return difflib.SequenceMatcher(None, a, b).ratio() >= 0.9


# --------------------------------------------------------------------------- #
# API
# --------------------------------------------------------------------------- #
def _auth(api_key: str) -> tuple[dict, dict]:
    """Return ``(params, headers)`` for either kind of TMDB credential.

    v4 read access tokens are JWTs and go in a bearer header; the older v3 keys
    are a query parameter. Accepting both means a key copied from either half of
    the TMDB settings page works.
    """
    if api_key.startswith("ey") and api_key.count(".") == 2:
        return {}, {"Authorization": f"Bearer {api_key}"}
    return {"api_key": api_key}, {}


async def _get(
    http: httpx.AsyncClient, api_key: str, path: str, params: Optional[dict] = None
) -> Optional[dict]:
    """GET a TMDB endpoint, returning ``None`` on any failure."""
    auth_params, headers = _auth(api_key)
    try:
        resp = await http.get(
            f"{_API_BASE}{path}",
            params={**(params or {}), **auth_params},
            headers=headers,
            timeout=_TIMEOUT_SECONDS,
            follow_redirects=True,
        )
        resp.raise_for_status()
        return resp.json()
    except Exception as exc:
        logger.warning("tmdb: %s failed: %s", path, exc)
        return None


def _year_of(date: Optional[str]) -> Optional[str]:
    """The year out of a TMDB ``YYYY-MM-DD``, or ``None``."""
    if not date:
        return None
    match = re.match(r"(\d{4})", str(date))
    return match.group(1) if match else None


def _people(crew: list, jobs: tuple[str, ...]) -> tuple[str, ...]:
    """Names credited with any of ``jobs``, de-duplicated, in job order."""
    out: list[str] = []
    for job in jobs:
        for member in crew:
            if member.get("job") != job:
                continue
            name = str(member.get("name") or "").strip()
            if name and name not in out:
                out.append(name)
    return tuple(out)


def _image_url(*paths: Optional[str]) -> Optional[str]:
    """Full CDN URL for the first path that exists."""
    for path in paths:
        if path:
            return f"{_IMAGE_BASE}{path}"
    return None


async def _search(
    http: httpx.AsyncClient,
    api_key: str,
    kind: str,
    query: str,
    language: str,
    year: Optional[str],
) -> Optional[dict]:
    """First plausible search result for ``query``, or ``None``."""
    params: dict[str, Any] = {"query": query, "language": language}
    if year:
        params["year" if kind == "movie" else "first_air_date_year"] = year
    data = await _get(http, api_key, f"/search/{kind}", params)
    results = (data or {}).get("results") or []

    # Retry without the year rather than come back empty: players report the
    # year of the file, which for a re-release disagrees with TMDB's.
    if not results and year:
        data = await _get(
            http, api_key, f"/search/{kind}", {"query": query, "language": language}
        )
        results = (data or {}).get("results") or []

    def name_of(entry: dict) -> str:
        key = "title" if kind == "movie" else "name"
        return str(entry.get(key) or entry.get(f"original_{key}") or "")

    # Exact before approximate, across the whole page rather than down it: TMDB
    # ranks by popularity, so a search for "Alien" can list "Alien: Romulus"
    # above the 1979 film. Only once nothing matches outright does a subtitled
    # or misspelt hit become the best available answer.
    for entry in results:
        if _exact(name_of(entry), query):
            return entry
    for entry in results:
        if _plausible(name_of(entry), query):
            return entry
    if results:
        logger.info("tmdb: no %s result resembles %r", kind, query)
    return None


async def _movie(
    http: httpx.AsyncClient, api_key: str, query: str, language: str, year: Optional[str]
) -> Optional[Title]:
    found = await _search(http, api_key, "movie", query, language, year)
    if found is None:
        return None

    detail = await _get(
        http,
        api_key,
        f"/movie/{found['id']}",
        {"language": language, "append_to_response": "credits"},
    )
    if detail is None:
        return None

    credits = detail.get("credits") or {}
    crew = credits.get("crew") or []
    return Title(
        title=str(detail.get("title") or found.get("title") or query),
        year=_year_of(detail.get("release_date")),
        directors=_people(crew, ("Director",)),
        writers=_people(crew, _WRITING_JOBS),
        cast=tuple(
            str(person.get("name") or "").strip()
            for person in (credits.get("cast") or [])[:_CAST_LIMIT]
            if person.get("name")
        ),
        image_url=_image_url(detail.get("backdrop_path"), detail.get("poster_path")),
    )


async def _episode_detail(
    http: httpx.AsyncClient,
    api_key: str,
    show_id: int,
    season: str,
    episode: str,
    language: str,
) -> Optional[dict]:
    """The episode's own record, for its title and still."""
    try:
        season_no, episode_no = int(season), int(episode)
    except (TypeError, ValueError):
        return None
    return await _get(
        http,
        api_key,
        f"/tv/{show_id}/season/{season_no}/episode/{episode_no}",
        {"language": language},
    )


async def _tv(
    http: httpx.AsyncClient,
    api_key: str,
    query: str,
    language: str,
    year: Optional[str],
    season: Optional[str],
    episode: Optional[str],
    episode_title: Optional[str],
) -> Optional[Title]:
    found = await _search(http, api_key, "tv", query, language, year)
    if found is None:
        return None

    detail = await _get(
        http,
        api_key,
        f"/tv/{found['id']}",
        {"language": language, "append_to_response": "credits"},
    )
    if detail is None:
        return None

    still: Optional[str] = None
    if season and episode:
        record = await _episode_detail(
            http, api_key, found["id"], season, episode, language
        )
        if record:
            still = record.get("still_path")
            episode_title = episode_title or record.get("name")

    parts = []
    if season and episode:
        parts.append(f"S{season} E{episode}")
    if episode_title:
        parts.append(str(episode_title))

    credits = detail.get("credits") or {}
    creators = tuple(
        str(person.get("name") or "").strip()
        for person in (detail.get("created_by") or [])
        if person.get("name")
    )
    return Title(
        title=str(detail.get("name") or found.get("name") or query),
        year=_year_of(detail.get("first_air_date")),
        directors=creators,
        cast=tuple(
            str(person.get("name") or "").strip()
            for person in (credits.get("cast") or [])[:_CAST_LIMIT]
            if person.get("name")
        ),
        subtitle=" · ".join(parts) or None,
        image_url=_image_url(
            still, detail.get("backdrop_path"), detail.get("poster_path")
        ),
    )


async def lookup(
    http: httpx.AsyncClient,
    api_key: str,
    *,
    title: str,
    language: str = "en-US",
    year: Optional[str] = None,
    series: Optional[str] = None,
    season: Optional[str] = None,
    episode: Optional[str] = None,
) -> Optional[Title]:
    """Look ``title`` up on TMDB, or ``None`` when it cannot be identified.

    ``series`` switches to the television path, where ``title`` is taken as the
    episode name; without it this is a film. Results (misses included) are
    cached, so the watcher polling every few seconds costs one lookup per film.
    """
    if not api_key or not (title or series):
        return None

    query, parsed_year = split_year(series or title)
    year = year or parsed_year
    key = "|".join([series or "", title, year or "", season or "", episode or ""]).lower()

    cached = _cache_get(key)
    if cached is not _MISS:
        return cached

    try:
        if series:
            found = await _tv(
                http, api_key, query, language, year, season, episode, title
            )
        else:
            found = await _movie(http, api_key, query, language, year)
    except Exception:
        logger.exception("tmdb: lookup failed for %r", query)
        found = None

    # Cache misses too: a title TMDB does not know stays unknown, and the
    # watcher would otherwise re-ask every poll for as long as it plays.
    _cache_put(key, found)
    if found is not None:
        logger.info("tmdb: %r -> %s (%s)", query, found.title, found.year or "?")
    return found


async def download(http: httpx.AsyncClient, url: str) -> Optional[bytes]:
    """Fetch artwork off the TMDB CDN, or ``None`` on any failure."""
    try:
        resp = await http.get(
            url, timeout=_IMAGE_TIMEOUT_SECONDS, follow_redirects=True
        )
        resp.raise_for_status()
        return resp.content
    except Exception as exc:
        logger.warning("tmdb: artwork fetch failed (%s): %s", url, exc)
        return None
