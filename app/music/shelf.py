"""The finite shelf: the records that actually exist in the room.

Shazam identifies *recordings*, not pressings, so on vinyl it routinely answers
with a compilation, a reissue, or another artist's album that happens to carry
the same master. No amount of string cleverness fixes that -- a side of the Twin
Peaks soundtrack answering "Julee Cruise - Floating Into the Night" is not a bug,
those really are the same recordings. What does fix it is knowing which records
exist: that turns an open-ended guess into a lookup with two dozen answers.

Resolution runs in two passes, both at query time so the stored rows keep
whatever Shazam actually said:

1. **Direct match** -- a play whose album (or a listed alias) names a record on
   the shelf is pinned to it, tolerating edition suffixes ("(Collector's
   Edition)") and featured credits ("Jeff Wayne, Richard Burton & David Essex").
2. **Context** -- plays matching nothing are attributed to the shelf record
   playing around them, propagating through an unbroken chain of recognitions.
   This is what recovers the hard cases: seven tracks of a Twin Peaks side
   answering with the Julee Cruise album are anchored by the two that did name
   the soundtrack.

The premise is that the shelf is complete. A record played but not listed will
be absorbed into whatever known record it sits next to -- the fix for which is
to add it to the shelf, after which history re-groups itself.
"""

from __future__ import annotations

import difflib
import logging
import re
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Iterator, Optional

if TYPE_CHECKING:  # pragma: no cover - import cycle only matters for typing
    from .store import Play

logger = logging.getLogger(__name__)

#: Album titles are compared with punctuation flattened, so "Apostrophe (')",
#: "Jeff Wayne's ..." and "Так закалялась сталь" all reduce to bare words.
#: ``\w`` is Unicode-aware, which keeps Cyrillic intact.
_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)
_SPACE = re.compile(r"\s+")

#: Where a credit stops naming the act and starts naming the guests. Shazam
#: credits featured performers per track, so one record arrives as "Jeff Wayne &
#: Richard Burton", "Jeff Wayne, Richard Burton & David Essex", and so on.
_CREDIT_TAIL = re.compile(
    r"\s*(?:,|&|/|\+|\bfeat\.?\b|\bfeaturing\b|\bwith\b|\bvs\.?\b)\s*",
    re.IGNORECASE,
)

#: A fuzzy album match needs at least this much title to work with, below which
#: near-misses are too easy ("Doom" vs "Boom").
_FUZZY_MIN_CHARS = 10
_FUZZY_RATIO = 0.85

#: How many tracks one unrecognized answer may contribute before it stops
#: looking like a misfire. A compilation that keeps naming the studio album a
#: track came from does so a track at a time; a solid run of one unknown album
#: is more likely a record that simply is not on the list yet, and is better
#: left visibly unidentified than folded into its neighbour.
_MAX_ADJACENT_TRACKS = 3

#: No single record plays for longer than this. A double LP runs to roughly
#: ninety minutes, so anything beyond is several records and a backstop against
#: one known record claiming a whole evening around it.
_MAX_RECORD = timedelta(minutes=110)


def normalize(text: Optional[str]) -> str:
    """Casefold and strip punctuation, for comparison only."""
    if not text:
        return ""
    return _SPACE.sub(" ", _PUNCT.sub(" ", text.casefold())).strip()


def lead_credit(artist: Optional[str]) -> str:
    """The act, without the guests: "Jeff Wayne, Richard Burton & …" -> "jeff wayne"."""
    if not artist:
        return ""
    return normalize(_CREDIT_TAIL.split(artist, maxsplit=1)[0])


def artists_compatible(a: Optional[str], b: Optional[str]) -> bool:
    """Whether two credits can name the same act.

    Missing information is not a contradiction: plenty of shelf lines are just
    an album title, and Shazam sometimes returns no artist at all.
    """
    if not a or not b:
        return True
    na, nb = normalize(a), normalize(b)
    if na == nb or na in nb or nb in na:
        return True
    return bool(lead_credit(a)) and lead_credit(a) == lead_credit(b)


def _is_prefix(short: str, long: str) -> bool:
    """Whether ``short`` starts ``long`` on a word boundary."""
    if not short or not long or not long.startswith(short):
        return False
    return len(long) == len(short) or long[len(short)] == " "


def _titles_match(shelf_title: str, played: str) -> bool:
    """Whether a played album names a shelf title.

    Prefix rather than substring, in both directions: it lets "Kind of Blue"
    absorb "(Legacy Edition)" and "Doom" absorb "(Original Game Soundtrack)"
    without letting "Hits" match everything on the shelf.
    """
    if not shelf_title or not played:
        return False
    if shelf_title == played:
        return True
    if _is_prefix(shelf_title, played) or _is_prefix(played, shelf_title):
        return True
    if min(len(shelf_title), len(played)) < _FUZZY_MIN_CHARS:
        return False
    ratio = difflib.SequenceMatcher(None, shelf_title, played).ratio()
    return ratio >= _FUZZY_RATIO


@dataclass
class ShelfRecord:
    """One record you own."""

    album: str
    artist: Optional[str] = None
    #: Extra titles that mean this record. The escape hatch for releases Shazam
    #: names differently, e.g. the US "Sorcerer's Stone" retitling.
    aliases: tuple[str, ...] = ()
    key: str = field(init=False)
    titles: tuple[str, ...] = field(init=False)

    def __post_init__(self) -> None:
        self.key = normalize(f"{self.artist or ''} {self.album}")
        seen = [normalize(self.album), *(normalize(a) for a in self.aliases)]
        self.titles = tuple(dict.fromkeys(t for t in seen if t))

    def to_dict(self) -> dict:
        return {
            "album": self.album,
            "artist": self.artist,
            "aliases": list(self.aliases),
            "key": self.key,
        }


def _parse_line(line: str) -> Optional[ShelfRecord]:
    """Parse ``Artist - Album | alias | alias``; artist and aliases optional."""
    text = line.split("#", 1)[0].strip()
    if not text:
        return None

    parts = [part.strip() for part in text.split("|")]
    head, aliases = parts[0], tuple(p for p in parts[1:] if p)
    if not head:
        return None

    # Only a spaced dash separates artist from album, so hyphenated titles and
    # year ranges ("The Anthology 1970-1998") survive intact.
    split = re.split(r"\s+[-\u2013\u2014]\s+", head, maxsplit=1)
    if len(split) == 2 and split[0] and split[1]:
        return ShelfRecord(album=split[1], artist=split[0], aliases=aliases)
    return ShelfRecord(album=head, aliases=aliases)


class Shelf:
    """The collection, and the lookup from a Shazam answer onto it."""

    def __init__(self, records: Iterable[ShelfRecord] = ()) -> None:
        self.records = list(records)

    def __len__(self) -> int:
        return len(self.records)

    def __bool__(self) -> bool:
        return bool(self.records)

    def __iter__(self) -> Iterator[ShelfRecord]:
        return iter(self.records)

    @classmethod
    def parse(cls, text: str) -> "Shelf":
        records = [rec for rec in map(_parse_line, text.splitlines()) if rec]
        return cls(records)

    def match(
        self, album: Optional[str], artist: Optional[str]
    ) -> Optional[ShelfRecord]:
        """The record this answer names, or ``None``.

        Where several fit, the most specific wins -- otherwise "Wish You Were
        Here" would swallow the 50th anniversary pressing sitting next to it on
        the shelf, and "Greatest Hits" would swallow "Greatest Hits II".
        """
        played = normalize(album)
        if not played:
            return None

        best: Optional[ShelfRecord] = None
        best_score: tuple[bool, int] = (False, 0)
        for record in self.records:
            if not artists_compatible(record.artist, artist):
                continue
            for title in record.titles:
                if not _titles_match(title, played):
                    continue
                score = (title == played, len(title))
                if best is None or score > best_score:
                    best, best_score = record, score
                break
        return best


def resolve_shelf(
    plays: list["Play"], shelf: Shelf, gap_minutes: int
) -> None:
    """Pin each play to a shelf record, in place.

    Plays are expected in chronological order. Anything left unpinned belongs to
    a stretch of listening with no recognizable record in it, and is left
    exactly as Shazam reported so the ordinary heuristics still apply.
    """
    if not shelf or not plays:
        return

    for play in plays:
        play.shelf = shelf.match(play.album, play.artist)

    # A chain is an unbroken stretch of listening: every play within the album
    # gap of the one before it. Silence longer than that ends the record, so
    # context must not carry across it.
    gap = timedelta(minutes=gap_minutes)
    start = 0
    for index in range(1, len(plays) + 1):
        ended = index == len(plays) or (
            plays[index].started_at - plays[index - 1].ended_at > gap
        )
        if ended:
            _propagate(plays[start:index])
            start = index


class _Block:
    """Consecutive plays reporting the same album -- one answer, however often
    Shazam repeated it."""

    def __init__(self, play: "Play") -> None:
        self.album = normalize(play.album)
        self.plays: list["Play"] = [play]
        self.record: Optional[ShelfRecord] = play.shelf

    def add(self, play: "Play") -> None:
        self.plays.append(play)
        self.record = self.record or play.shelf

    @property
    def started_at(self):
        return self.plays[0].started_at

    @property
    def ended_at(self):
        return self.plays[-1].ended_at

    def apply(self) -> None:
        """Push the block's verdict down onto the plays that lacked one."""
        if self.record is None:
            return
        for play in self.plays:
            if play.shelf is None:
                play.shelf = self.record
                play.corrected_from = play.album or "no album"


def _blocks(chain: list["Play"]) -> list[_Block]:
    blocks: list[_Block] = []
    for play in chain:
        album = normalize(play.album)
        # An album-less answer is evidence of nothing, so it never extends or
        # starts a shared block.
        if blocks and album and blocks[-1].album == album:
            blocks[-1].add(play)
        else:
            blocks.append(_Block(play))
    return blocks


def _bracketed(blocks: list[_Block], anchored: list[_Block]) -> None:
    """Claim unknown albums that are playing *through* a known record.

    Blocks reporting the same unknown album are one record however far apart
    they sit, so when they bracket a known record, that is what was on: the
    seven tracks a Twin Peaks side reports as "Julee Cruise - Floating Into the
    Night" surround the two that name the soundtrack. Strong enough evidence to
    take a whole side at once, which the run-length limit below would not.
    """
    groups: dict[str, list[_Block]] = {}
    for position, block in enumerate(blocks):
        if block.record is None:
            # Album-less answers are evidence of nothing, so they are kept apart
            # from each other (hence the position in the key).
            groups.setdefault(block.album or f"#{position}", []).append(block)

    for group in groups.values():
        start, end = group[0].started_at, group[-1].ended_at
        inside = [a for a in anchored if start <= a.started_at <= end]
        if not inside or end - start > _MAX_RECORD:
            continue
        target = max(inside, key=lambda a: len(a.plays))
        for block in group:
            block.record = target.record


def _grow(blocks: list[_Block], position: int, step: int) -> None:
    """Extend one known record outward through the music beside it."""
    anchor = blocks[position]
    start, end = anchor.started_at, anchor.ended_at
    index = position + step
    while 0 <= index < len(blocks):
        block = blocks[index]
        if block.record is not None:
            if block.record.key != anchor.record.key:
                break  # another record's territory; the side ended here
            start, end = min(start, block.started_at), max(end, block.ended_at)
            index += step
            continue
        if len(block.plays) > _MAX_ADJACENT_TRACKS:
            break
        grown_start = min(start, block.started_at)
        grown_end = max(end, block.ended_at)
        if grown_end - grown_start > _MAX_RECORD:
            break
        block.record = anchor.record
        start, end = grown_start, grown_end
        index += step


def _propagate(chain: list["Play"]) -> None:
    """Attribute unrecognized plays in one chain to the record around them.

    Works on blocks of consecutive identical answers rather than on individual
    plays, and spreads by *contiguity* rather than by proximity in time. That
    distinction is what handles a compilation, where Shazam names the studio
    album each track originally came from and may only recognize the record
    itself once, at the very end of the side: measuring from that lone match,
    the first track looks half an hour adrift, but nothing interrupts the run
    between them.

    A record therefore extends outward until it meets another record, a solid
    run of some unknown album, or a length no single record could have.
    """
    blocks = _blocks(chain)
    anchored = [block for block in blocks if block.record is not None]
    if not anchored:
        return  # nothing known was playing; leave the raw answers alone

    _bracketed(blocks, anchored)
    for position in [i for i, b in enumerate(blocks) if b.record is not None]:
        _grow(blocks, position, -1)
        _grow(blocks, position, 1)
    for block in blocks:
        block.apply()


class ShelfFile:
    """The shelf as an editable file, re-read whenever it changes on disk.

    A plain text file rather than a table: it is two dozen lines that change a
    few times a year, and this way it can be edited in the web UI, over SSH, or
    kept in a backup, with the same result.
    """

    def __init__(self, path: Path | str) -> None:
        self._path = Path(path)
        self._shelf = Shelf()
        self._stamp: Optional[tuple[float, int]] = None

    @property
    def path(self) -> Path:
        return self._path

    def text(self) -> str:
        try:
            return self._path.read_text(encoding="utf-8")
        except OSError:
            return ""

    def load(self) -> Shelf:
        """The current shelf, re-parsed only when the file has changed."""
        try:
            stat = self._path.stat()
            stamp = (stat.st_mtime, stat.st_size)
        except OSError:
            self._shelf, self._stamp = Shelf(), None
            return self._shelf

        if stamp != self._stamp:
            self._shelf = Shelf.parse(self.text())
            self._stamp = stamp
            logger.info("Shelf loaded: %d records from %s", len(self._shelf), self._path)
        return self._shelf

    def save(self, text: str) -> Shelf:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(text, encoding="utf-8")
        self._stamp = None
        return self.load()
