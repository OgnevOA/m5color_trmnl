"""Looking records up in MusicBrainz, to fill the shelf in.

The shelf only has to be typed once, and typing it is the boring part. This
module turns "Queen, Greatest Hits II" into the record itself: the sleeve, the
seventeen tracks, the year, the label and the pressing.

The track list is the point. A shelf line only says what a record is *called*,
which leaves Shazam's answer to be reconciled by title; a track list says what is
*on* it, which identifies a play outright -- "Under Pressure" credited to "Queen
& David Bowie" is simply track two of a record on the shelf.

Two requests per record, both verified against the live API:

1. ``/ws/2/release-group?query=...`` searches for candidates. A release group is
   the album as an idea ("Greatest Hits II"), independent of pressing.
2. ``/ws/2/release?release-group=<mbid>&inc=recordings+labels+media`` browses
   every pressing *with its track list* in one call, out of which
   :func:`_best_release` picks the vinyl.

MusicBrainz permits about one request a second per client, shared with the cover
lookup in :mod:`app.artwork` -- hence the common throttle. Everything fails soft:
a lookup that comes back empty leaves a record with just its name, which is
exactly the shelf we had before.
"""

from __future__ import annotations

import asyncio
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from typing import Optional

import httpx

from ..artwork import MB_USER_AGENT, caa_front, http_get, mb_throttle
from .shelf import artists_compatible, normalize

logger = logging.getLogger(__name__)

_RELEASE_GROUP_URL = "https://musicbrainz.org/ws/2/release-group"
_RELEASE_URL = "https://musicbrainz.org/ws/2/release"

#: Enough candidates to find the right pressing without turning the picker into
#: a catalogue of its own.
SEARCH_LIMIT = 8

#: Pressings per release group to weigh up. Popular albums have dozens of
#: reissues; the vinyl ones are rarely far down the list.
_RELEASE_LIMIT = 100

#: Cover size stored for a shelf record: a web grid thumbnail, not a panel
#: rendition. The display path resolves its own, larger art per play.
COVER_PX = 500

#: Cover size for search results, where a dozen may be on screen at once.
THUMB_PX = 250


@dataclass
class Candidate:
    """One possible answer to a shelf search."""

    id: str
    album: str
    artist: str
    year: Optional[int] = None
    type: Optional[str] = None

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "album": self.album,
            "artist": self.artist,
            "year": self.year,
            "type": self.type,
        }


@dataclass
class Release:
    """A specific pressing: the object on the shelf, with its track list."""

    tracks: tuple[str, ...] = ()
    #: Titles the same album carries on *other* editions. An LP side pressed as
    #: one band ("Principles of Lust") is three tracks on the CD, and Shazam
    #: names what it hears, so recognizing a record means knowing both.
    alt_tracks: tuple[str, ...] = ()
    year: Optional[int] = None
    label: Optional[str] = None
    format: Optional[str] = None
    discs: int = 1
    release_id: Optional[str] = None
    country: Optional[str] = None


def _year(date: Optional[str]) -> Optional[int]:
    """Leading year of a MusicBrainz date ("1991-10-28" -> 1991)."""
    if not date:
        return None
    try:
        return int(str(date)[:4])
    except ValueError:
        return None


def _credit(entry: dict) -> str:
    """Flatten an artist-credit list into the string it prints as.

    MusicBrainz splits credits into parts with join phrases, so "Queen & David
    Bowie" arrives as three pieces; reassembling keeps the punctuation the
    release actually uses.
    """
    parts = entry.get("artist-credit") or []
    out: list[str] = []
    for part in parts:
        if isinstance(part, str):
            out.append(part)
            continue
        name = part.get("name") or (part.get("artist") or {}).get("name") or ""
        out.append(name + (part.get("joinphrase") or ""))
    return "".join(out).strip()


def _lucene(value: str) -> str:
    """Escape a value for use inside a quoted Lucene field query."""
    return value.replace('"', " ").replace("\\", " ").strip()


#: MusicBrainz answers 503 when it feels crowded, even inside the documented
#: rate limit, so patient retries are part of using it at all. Nothing here is
#: interactive enough to mind waiting half a minute for an answer.
_RETRIES = 4
_RETRY_BACKOFF_SECONDS = 3.0


async def _mb_get(http: httpx.AsyncClient, url: str, params: dict) -> Optional[dict]:
    """Rate-limited MusicBrainz GET returning parsed JSON, or ``None``."""
    for attempt in range(_RETRIES):
        await mb_throttle()
        resp = await http_get(
            http,
            url,
            params={**params, "fmt": "json"},
            headers={"User-Agent": MB_USER_AGENT},
        )
        if resp is not None:
            try:
                return resp.json()
            except Exception as exc:
                logger.warning("musicbrainz parse failed (%s): %s", url, exc)
                return None
        if attempt < _RETRIES - 1:
            await asyncio.sleep(_RETRY_BACKOFF_SECONDS * (attempt + 1))
    logger.warning("musicbrainz gave up after %d attempts (%s)", _RETRIES, url)
    return None


def _parse_candidates(data: Optional[dict]) -> list[Candidate]:
    out: list[Candidate] = []
    for group in (data or {}).get("release-groups") or []:
        rgid = group.get("id")
        title = group.get("title")
        if not rgid or not title:
            continue
        out.append(
            Candidate(
                id=rgid,
                album=title,
                artist=_credit(group),
                year=_year(group.get("first-release-date")),
                type=group.get("primary-type"),
            )
        )
    return out


def _rank(album: str, artist: Optional[str]):
    """Sort key putting the record you asked for above what merely resembles it.

    MusicBrainz ranks by text relevance, which is not what a record collection
    wants. It floats later repackagings above the original ("Greatest Hits II"
    answers with a 2008 two-CD compilation before the 1991 album), and singles
    above the album they came off ("Harry Potter and the Philosopher's Stone"
    answers with a promo before the soundtrack). So: the exact title first, then
    the right artist, then an album over a single, then the earliest year --
    which is the record itself rather than anything issued in its wake.
    """
    wanted = normalize(album)

    def key(item: tuple[int, Candidate]) -> tuple:
        position, candidate = item
        return (
            normalize(candidate.album) != wanted,
            not artists_compatible(candidate.artist, artist),
            (candidate.type or "") != "Album",
            candidate.year or 9999,
            position,
        )

    return key


async def search(
    http: httpx.AsyncClient,
    album: str,
    artist: Optional[str] = None,
    *,
    limit: int = SEARCH_LIMIT,
) -> list[Candidate]:
    """Release groups matching an album title, best first.

    ``artist`` narrows the query when given, and always informs the ranking.

    Runs the precise query first -- fielded and quoted, which is an exact phrase
    match -- and only if that finds nothing falls back to loose terms. The
    precise form is what distinguishes "Greatest Hits" from "Greatest Hits II";
    the loose form is what finds a record filed under a different name, such as
    "Twin Peaks Soundtrack", which MusicBrainz calls "Soundtrack From Twin
    Peaks" and returns nothing at all for as a phrase.
    """
    album = (album or "").strip()
    artist = (artist or "").strip()
    if not album:
        return []

    precise = f'releasegroup:"{_lucene(album)}"'
    if artist:
        precise = f'artist:"{_lucene(artist)}" AND {precise}'

    # Over-fetch so the re-ranking has the right record to find: the one we want
    # is sometimes several places down MusicBrainz's own list.
    fetch = max(limit, SEARCH_LIMIT)
    candidates = _parse_candidates(
        await _mb_get(http, _RELEASE_GROUP_URL, {"query": precise, "limit": fetch})
    )
    if not candidates:
        loose = f"{artist} {album}".strip()
        candidates = _parse_candidates(
            await _mb_get(http, _RELEASE_GROUP_URL, {"query": loose, "limit": fetch})
        )

    ranked = sorted(enumerate(candidates), key=_rank(album, artist))
    return [candidate for _, candidate in ranked][:limit]


def _tracks(release: dict) -> tuple[str, ...]:
    """Every track title across a release's discs, in order."""
    titles: list[str] = []
    for medium in release.get("media") or []:
        for track in medium.get("tracks") or []:
            title = (track.get("title") or "").strip()
            if title:
                titles.append(title)
    return tuple(titles)


def _formats(release: dict) -> list[str]:
    return [
        (medium.get("format") or "").strip()
        for medium in release.get("media") or []
        if medium.get("format")
    ]


def _is_vinyl(release: dict) -> bool:
    return any("vinyl" in fmt.lower() for fmt in _formats(release))


def _format_label(release: dict) -> Optional[str]:
    """How to describe the pressing: "2 x 12" Vinyl", "Vinyl", or nothing."""
    formats = _formats(release)
    if not formats:
        return None
    first = formats[0]
    return f"{len(formats)} x {first}" if len(formats) > 1 else first


def _best_release(releases: list[dict]) -> Optional[dict]:
    """The pressing most likely to be the one on the shelf.

    A release group is a grab bag: alongside the album sit promo singles, radio
    edits and hundred-track anniversary boxes, any of which would hand us a
    track list that is not the record. What separates the album from those is
    that pressings of it agree -- a dozen editions all carry the same fourteen
    songs, while the outliers each disagree in their own way. So take the track
    count most pressings share, and choose within that: vinyl first, since that
    is the collection, then the earliest, which is the album rather than a
    reissue.
    """
    usable = [r for r in releases if _tracks(r)]
    if not usable:
        return releases[0] if releases else None

    counts = Counter(len(_tracks(r)) for r in usable)
    typical = max(counts, key=lambda n: (counts[n], n))
    agreed = [r for r in usable if len(_tracks(r)) == typical] or usable

    return min(
        agreed,
        key=lambda r: (
            not _is_vinyl(r),
            not _formats(r),
            _year(r.get("date")) or 9999,
        ),
    )


#: How much longer another edition's track list may be before it stops being
#: the same record. A reissue picking up a bonus track or two still is; the
#: anniversary box, with a disc of demos, is not -- and its titles would file
#: plays against a record nobody owns.
_ALT_TRACK_SLACK = 1.25


def _alt_tracks(releases: list[dict], chosen: tuple[str, ...]) -> tuple[str, ...]:
    """Titles from sibling editions that the chosen pressing does not list.

    Pressings word the same song differently, and Shazam may answer with either
    wording, so the index is worth widening -- but only across editions holding
    much the same record.
    """
    if not chosen:
        return ()
    known = {normalize(title) for title in chosen}
    limit = int(len(chosen) * _ALT_TRACK_SLACK)
    extra: list[str] = []
    for release in releases:
        titles = _tracks(release)
        if not titles or len(titles) > limit:
            continue
        for title in titles:
            key = normalize(title)
            if key and key not in known:
                known.add(key)
                extra.append(title)
    return tuple(extra)


async def detail(http: httpx.AsyncClient, release_group_id: str) -> Release:
    """The pressing details for a release group: tracks, year, label, format.

    One browse request covers every release in the group *including* its media
    and recordings, so a record costs a single call here however many reissues
    it has.
    """
    data = await _mb_get(
        http,
        _RELEASE_URL,
        {
            "release-group": release_group_id,
            "inc": "recordings+labels+media",
            "limit": _RELEASE_LIMIT,
        },
    )
    if data is None:
        return Release()

    releases = data.get("releases") or []
    best = _best_release(releases)
    if best is None:
        return Release()

    labels = [
        info["label"]["name"]
        for info in best.get("label-info") or []
        if (info.get("label") or {}).get("name")
    ]
    return Release(
        tracks=_tracks(best),
        alt_tracks=_alt_tracks(releases, _tracks(best)),
        # This pressing's date. The release *group* carries the album's own year,
        # which is what a shelf shows -- see :func:`released`.
        year=_year(best.get("date")),
        label=labels[0] if labels else None,
        format=_format_label(best),
        discs=len(best.get("media") or []) or 1,
        release_id=best.get("id"),
        country=best.get("country"),
    )


async def cover(
    http: httpx.AsyncClient, release_group_id: str, target_px: int = COVER_PX
) -> Optional[bytes]:
    """Sleeve scan for a release group from the Cover Art Archive."""
    return await caa_front(http, release_group_id, target_px)


@dataclass
class Lookup:
    """Everything the shelf wants about a record, from one search."""

    candidate: Optional[Candidate] = None
    release: Release = field(default_factory=Release)

    @property
    def found(self) -> bool:
        return self.candidate is not None


#: A bare number, or a roman numeral of at least two characters. These are the
#: tokens that distinguish rather than describe: "Greatest Hits II" is not
#: "Greatest Hits", and "Doom 2016" is not "Doom Eternal". Ordinals carrying a
#: suffix ("50th") are excluded on purpose -- those name an edition of a record,
#: not a different record.
_DISTINGUISHING = re.compile(r"^(?:\d+|[ivxlcdm]{2,})$")


def _numbering(title: str) -> set[str]:
    return {word for word in title.split() if _DISTINGUISHING.match(word)}


#: Words that describe an issue of a record rather than name a different one.
#: A title may pick up any number of these and still be the same record.
_EDITION_WORDS = frozenset(
    """
    a an and the of from by in on with
    original motion picture soundtrack score music inspired game series
    limited event edition deluxe expanded extended special collector collectors
    remaster remastered reissue anniversary version mix remix
    mono stereo bonus disc vinyl lp ep cd complete definitive
    """.split()
)

#: What introduces a subtitle. Whatever follows describes the record named
#: before it, so "Twin Peaks: Limited Event Series Soundtrack" is Twin Peaks.
_SUBTITLE = re.compile(r"[:(\[\u2013\u2014]|\s-\s")


def _subtitled(short: str, long_raw: str) -> bool:
    """Whether ``long_raw`` is ``short`` followed by a subtitle."""
    head = _SUBTITLE.split(long_raw, maxsplit=1)[0]
    return bool(head) and normalize(head) == short


def plausible(candidate: Candidate, album: str, artist: Optional[str]) -> bool:
    """Whether a search hit is close enough to accept without being asked.

    The gate exists because a track list is not decoration: it decides which
    record a play belongs to. Attaching the wrong one would silently mis-file
    listening history, which is worse than leaving a record with only its name,
    so anything doubtful is left for a person to pick.

    One title may therefore carry words the other does not, but only where those
    words describe an issue of the record rather than name a different one --
    either as a subtitle ("Twin Peaks: Limited Event Series Soundtrack") or as
    plain description ("Twin Peaks Soundtrack"). Extra words that name something
    are what separate a record from its sequel, so "Doom" declines to be "Doom
    Eternal" and waits to be picked by hand. Numbering must agree outright.
    """
    if not artists_compatible(candidate.artist, artist):
        return False

    wanted, found = normalize(album), normalize(candidate.album)
    if _numbering(wanted) != _numbering(found):
        return False
    if wanted == found:
        return True

    mine, theirs = set(wanted.split()), set(found.split())
    if mine < theirs:
        short, long_raw, extra = wanted, candidate.album, theirs - mine
    elif theirs < mine:
        short, long_raw, extra = found, album, mine - theirs
    else:
        return False

    return extra <= _EDITION_WORDS or _subtitled(short, long_raw)


async def lookup(
    http: httpx.AsyncClient,
    album: str,
    artist: Optional[str] = None,
    aliases: tuple[str, ...] = (),
) -> Lookup:
    """Search for a record and pull its details in one go.

    Used for bulk enrichment, where nobody is around to choose. Returns nothing
    rather than a guess when no candidate is clearly the record asked for.

    Aliases are tried in turn after the main title, which is what they are for:
    a shelf line reading "The Anthology 1970-1998" is filed by MusicBrainz as
    plain "The Anthology".
    """
    for title in (album, *aliases):
        for candidate in await search(http, title, artist):
            if not plausible(candidate, title, artist):
                continue
            return Lookup(
                candidate=candidate, release=await detail(http, candidate.id)
            )
    return Lookup()


def released(candidate: Optional[Candidate], release: Release) -> Optional[int]:
    """Year to show for a record: the album's, not the repress's."""
    if candidate is not None and candidate.year:
        return candidate.year
    return release.year
