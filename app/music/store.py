"""Listening-history storage: track plays, album spins, and cover art.

One shared SQLite file for the whole process (there is one physical record
player, so this is deliberately *not* per device). Two tables:

* ``plays`` -- one row per recognized track, spanning ``started_at`` ..
  ``ended_at``. The bridge re-recognizes the same track every few minutes while
  it plays, so a row is *extended* rather than duplicated (see :meth:`record`).
* ``covers`` -- one cached image per album, keyed by a hash of artist+album, so
  a record you play weekly costs a single artwork lookup ever.

Album **sessions** (the dashboard's primary unit) are derived from ``plays`` at
query time rather than stored -- see :meth:`sessions`.
"""

from __future__ import annotations

import hashlib
import logging
import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

from ..db import Database
from ..home_assistant import TurntableTrack
from .shelf import ShelfFile, ShelfRecord, resolve_shelf

logger = logging.getLogger(__name__)

MUSIC_SCHEMA = """
CREATE TABLE IF NOT EXISTS plays (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    ended_at   TEXT NOT NULL,
    title      TEXT NOT NULL,
    artist     TEXT,
    album      TEXT,
    year       TEXT,
    label      TEXT,
    genre      TEXT,
    signature  TEXT NOT NULL,
    cover_id   TEXT,
    confidence INTEGER
);

CREATE TABLE IF NOT EXISTS covers (
    cover_id   TEXT PRIMARY KEY,
    path       TEXT NOT NULL,
    width      INTEGER,
    height     INTEGER,
    source     TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_plays_started ON plays(started_at);
CREATE INDEX IF NOT EXISTS idx_plays_signature ON plays(signature);
"""

#: A play seen only once has zero measured length (started_at == ended_at), and
#: even a repeatedly-confirmed one ends at its *last* recognition rather than
#: the true end of the track. Listening time is therefore reported as
#: approximate, with each session floored to a plausible single-track length.
MIN_SESSION_SECONDS = 150

#: How long after its last confirmation an open play still counts as "now
#: playing". The bridge re-recognizes every few minutes; beyond this the record
#: has almost certainly stopped.
NOW_PLAYING_STALE_SECONDS = 8 * 60

# --- Stylus odometer -------------------------------------------------------
# The groove is one long spiral, and its pitch is minuscule next to its
# circumference, so per revolution the stylus traces very nearly a circle at the
# mean radius. Bounds are the RIAA's recorded band for a 12" LP: 11.5" maximum
# and 4.75" minimum recorded diameter.
_LP_OUTER_RADIUS_M = 0.146
_LP_INNER_RADIUS_M = 0.060
_LP_RPM = 100 / 3  # 33 1/3

#: Groove metres traced per second of playback: about 21.6 m per minute, which
#: puts a 20-minute side at ~430 m -- the length usually quoted for an LP side.
#: Assumes a collection of 12" records at 33 1/3 rpm throughout; 45s and 7"
#: singles trace a longer and a shorter groove respectively, so a shelf with
#: many of those will read a little low.
STYLUS_METRES_PER_SECOND = (
    2 * math.pi * ((_LP_OUTER_RADIUS_M + _LP_INNER_RADIUS_M) / 2) * _LP_RPM / 60
)

#: Equatorial circumference (WGS84), for expressing the odometer as a journey.
#: A lap needs some 31,000 hours of playback, so the figure stays a fraction of
#: a percent for years -- which is the fun of it.
EARTH_CIRCUMFERENCE_M = 40_075_017


def _utc(value: datetime) -> str:
    """Serialize a datetime as a UTC ISO string."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _parse(value: str) -> datetime:
    """Parse a stored ISO timestamp, assuming UTC when it carries no offset."""
    parsed = datetime.fromisoformat(value)
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def cover_key(artist: Optional[str], album: Optional[str], title: str) -> str:
    """Stable cover id for an album (or for a track when it has no album).

    Deterministic so a play row can reference its cover before the artwork has
    actually been fetched -- the recorder resolves it right after, and repeat
    plays of the same record land on the same key and reuse the cached file.
    """
    basis = f"{(artist or '').lower()}|{(album or title).lower()}"
    return hashlib.sha1(basis.encode("utf-8")).hexdigest()[:16]


@dataclass
class Play:
    """One recognized track, spanning first to last recognition."""

    id: int
    started_at: datetime
    ended_at: datetime
    title: str
    artist: Optional[str] = None
    album: Optional[str] = None
    year: Optional[str] = None
    label: Optional[str] = None
    genre: Optional[str] = None
    signature: str = ""
    cover_id: Optional[str] = None
    confidence: Optional[int] = None
    #: Set when this track was attributed to the surrounding record because
    #: Shazam's own match looked like a misfire (see :func:`group_sessions`).
    #: Presentation only -- the stored row keeps what Shazam actually said.
    corrected_from: Optional[str] = None
    #: The record from the shelf this play was resolved to, once
    #: :func:`~.shelf.resolve_shelf` has run. Also presentation only.
    shelf: Optional[ShelfRecord] = None

    @property
    def duration_seconds(self) -> int:
        return max(int((self.ended_at - self.started_at).total_seconds()), 0)

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "started_at": self.started_at.isoformat(),
            "ended_at": self.ended_at.isoformat(),
            "title": self.title,
            "artist": self.artist,
            "album": self.album,
            "year": self.year,
            "label": self.label,
            "genre": self.genre,
            "cover_id": self.cover_id,
            "confidence": self.confidence,
            "duration_seconds": self.duration_seconds,
            "corrected_from": self.corrected_from,
        }


@dataclass
class Session:
    """An album spin: consecutive plays of the same record."""

    album: Optional[str]
    artist: Optional[str]
    cover_id: Optional[str]
    year: Optional[str]
    tracks: list[Play] = field(default_factory=list)
    #: Identifies the shelf record this spin was resolved to, when the shelf
    #: recognized it. Spins keyed this way group by record rather than by the
    #: exact strings Shazam happened to return.
    shelf_key: Optional[str] = None
    #: The record itself, when there is one -- its sleeve and year outrank
    #: anything Shazam attached to the individual tracks.
    shelf: Optional[ShelfRecord] = None

    @property
    def started_at(self) -> datetime:
        return self.tracks[0].started_at

    @property
    def ended_at(self) -> datetime:
        return self.tracks[-1].ended_at

    @property
    def duration_seconds(self) -> int:
        """End-to-end length, floored so a one-recognition spin still counts.

        Measured across the whole spin rather than summed per track, because
        Shazam misses quiet intros and the gaps between tracks -- summing track
        spans would badly undercount how long the record was actually on.
        """
        span = int((self.ended_at - self.started_at).total_seconds())
        return max(span, MIN_SESSION_SECONDS)

    def to_dict(self) -> dict:
        return {
            "album": self.album,
            "artist": self.artist,
            "cover_id": self.cover_id,
            "year": self.year,
            "from_shelf": self.shelf_key is not None,
            "started_at": self.started_at.isoformat(),
            "ended_at": self.ended_at.isoformat(),
            "duration_seconds": self.duration_seconds,
            "track_count": len(self.tracks),
            "tracks": [track.to_dict() for track in self.tracks],
        }


@dataclass
class Listening:
    """An unbroken run of records: one sitting, however many albums it took."""

    spins: list[Session] = field(default_factory=list)

    @property
    def started_at(self) -> datetime:
        return self.spins[0].started_at

    @property
    def ended_at(self) -> datetime:
        return self.spins[-1].ended_at

    @property
    def duration_seconds(self) -> int:
        span = int((self.ended_at - self.started_at).total_seconds())
        return max(span, MIN_SESSION_SECONDS)

    def to_dict(self) -> dict:
        return {
            "started_at": self.started_at.isoformat(),
            "ended_at": self.ended_at.isoformat(),
            "duration_seconds": self.duration_seconds,
            "album_count": len(self.spins),
            "track_count": sum(len(spin.tracks) for spin in self.spins),
            "albums": [
                {
                    "album": spin.album,
                    "artist": spin.artist,
                    "cover_id": spin.cover_id,
                }
                for spin in self.spins
            ],
        }


def group_listening(sessions: list[Session], gap_minutes: int) -> list[Listening]:
    """Group album spins into sittings, split by any real break.

    A larger tolerance than the album gap by design: swapping the record,
    choosing the next one and topping up a drink is still the same evening, and
    the measured gap overstates the real one anyway (Shazam usually gives up
    somewhere before the run-out groove).
    """
    gap = timedelta(minutes=gap_minutes)
    runs: list[Listening] = []
    for session in sessions:
        current = runs[-1] if runs else None
        if current is not None and session.started_at - current.ended_at <= gap:
            current.spins.append(session)
            continue
        runs.append(Listening(spins=[session]))
    return runs


def _same_record(a: Session, b: Session) -> bool:
    """Whether two sessions are the same album by the same artist."""
    if a.shelf_key or b.shelf_key:
        # The shelf already decided what these were; don't second-guess it with
        # string heuristics. (Within one chain of listening the shelf resolves
        # either every play or none, so this never splits a run in half.)
        return False
    if not a.album or not b.album:
        return False
    return (
        a.album.lower() == b.album.lower()
        and (a.artist or "").lower() == (b.artist or "").lower()
    )


def _absorb_misfires(
    sessions: list[Session], gap: timedelta, max_tracks: int
) -> list[Session]:
    """Fold stray mid-record matches back into the record they interrupted.

    Shazam misfires regularly on vinyl: a track off the album on the platter
    gets matched to a compilation or a reissue that also carries it, so one
    track in the middle of a side reports a different album. Physically that
    reading is nonsense -- nobody swaps the record for a single track and swaps
    back -- so when a short run of foreign matches is bookended by the *same*
    album on both sides, and no boundary in the run exceeds the gap, the run is
    attributed to the surrounding record.

    Deliberately conservative:

    * Both bookends must be the same album **and** artist.
    * At most ``max_tracks`` foreign tracks may be absorbed, so a genuine
      record change is never swallowed. A change is also normally at the *end*
      of a run rather than sandwiched, which this rule ignores by construction.
    * The absorbed tracks' own artist is not checked, because the usual culprit
      is a compilation credited to someone else entirely ("Various Artists").

    Each absorbed track keeps what Shazam actually said in ``corrected_from``,
    so the correction is visible rather than silently rewriting history.
    """
    if max_tracks <= 0 or len(sessions) < 3:
        return sessions

    result = list(sessions)
    index = 0
    while index < len(result):
        base = result[index]
        if not base.album:
            index += 1
            continue

        # Look ahead for the same record returning after a short interruption.
        merged = False
        foreign = 0
        for ahead in range(index + 1, len(result)):
            candidate = result[ahead]
            # Any real silence in the middle means these are separate spins.
            if candidate.started_at - result[ahead - 1].ended_at > gap:
                break
            if _same_record(base, candidate):
                for between in result[index + 1 : ahead]:
                    for track in between.tracks:
                        track.corrected_from = track.album
                        track.album = base.album
                        track.cover_id = base.cover_id
                    base.tracks.extend(between.tracks)
                base.tracks.extend(candidate.tracks)
                base.tracks.sort(key=lambda t: t.started_at)
                del result[index + 1 : ahead + 1]
                merged = True
                break
            foreign += len(candidate.tracks)
            if foreign > max_tracks:
                break
        # On a merge, retry the same session: a side can misfire more than once.
        if not merged:
            index += 1
    return result


def _adopt_shelf_identity(sessions: list[Session]) -> None:
    """Give a shelf spin the record's own sleeve and year.

    The tracks pulled in by context carry whatever Shazam guessed -- the wrong
    cover, and a reissue's year. Where the shelf holds a sleeve of its own that
    settles it, and settles it the same way every time the record goes on, so a
    timeline shows one album its one cover. Otherwise the honest fallback is a
    track that actually named the record.
    """
    for session in sessions:
        if session.shelf_key is None:
            continue
        record = session.shelf
        if record is not None and record.has_cover:
            session.cover_id = record.art_id
            session.year = str(record.year) if record.year else session.year
            continue
        named = next(
            (track for track in session.tracks if track.corrected_from is None),
            None,
        )
        if named is not None:
            session.cover_id = named.cover_id
            session.year = named.year


def group_sessions(
    plays: list[Play], gap_minutes: int, misfire_tracks: int = 0
) -> list[Session]:
    """Group chronologically-ordered plays into album spins.

    On vinyl the album is the unit of listening, so consecutive plays of the
    same record collapse into one session. This means a side flip (a couple of
    silent minutes mid-record) does not split the spin, while the same album put
    on again hours later correctly becomes a second one.

    Plays already resolved against the shelf group by *record*, so the featured
    credit changing per track and the reissue's title differing from the
    original cannot split a side. Everything else falls back to comparing what
    Shazam returned, where plays with no album metadata (7" singles genuinely
    have none) stand alone rather than merging into whatever played next.

    ``misfire_tracks`` allows up to that many stray mid-record matches to be
    attributed back to the surrounding album -- see :func:`_absorb_misfires`.
    """
    gap = timedelta(minutes=gap_minutes)
    sessions: list[Session] = []
    for play in plays:
        current = sessions[-1] if sessions else None
        key = play.shelf.key if play.shelf else None
        in_reach = current is not None and play.started_at - current.ended_at <= gap
        if current is not None and in_reach:
            same = (
                key == current.shelf_key
                if key or current.shelf_key
                else bool(
                    play.album
                    and current.album
                    and play.album.lower() == current.album.lower()
                    and (play.artist or "").lower() == (current.artist or "").lower()
                )
            )
            if same:
                current.tracks.append(play)
                continue
        sessions.append(
            Session(
                album=play.shelf.album if play.shelf else play.album,
                artist=(play.shelf.artist or play.artist) if play.shelf else play.artist,
                cover_id=play.cover_id,
                year=play.year,
                shelf_key=key,
                shelf=play.shelf,
                tracks=[play],
            )
        )
    _adopt_shelf_identity(sessions)
    return _absorb_misfires(sessions, gap, misfire_tracks)


class MusicHistory:
    """Query and update the shared listening-history database."""

    def __init__(
        self,
        db: Database,
        covers_dir: Path,
        *,
        gap_minutes: int = 15,
        misfire_tracks: int = 0,
        session_gap_minutes: int = 30,
        shelf: Optional["ShelfFile"] = None,
        timezone_name: str = "UTC",
    ) -> None:
        self._db = db
        self._covers_dir = Path(covers_dir)
        self._gap_minutes = gap_minutes
        self._misfire_tracks = misfire_tracks
        self._session_gap_minutes = session_gap_minutes
        self._shelf = shelf
        try:
            self._tz = ZoneInfo(timezone_name)
        except Exception:
            logger.warning("Unknown timezone %s; using UTC", timezone_name)
            self._tz = ZoneInfo("UTC")

    @property
    def covers_dir(self) -> Path:
        return self._covers_dir

    @property
    def shelf(self) -> Optional[ShelfFile]:
        return self._shelf

    def _group(self, plays: list[Play]) -> list[Session]:
        """Resolve plays against the shelf, then collapse them into spins.

        Both steps happen per query rather than at record time, so editing the
        shelf re-groups the entire history -- there is nothing stored to migrate.
        """
        if self._shelf is not None:
            resolve_shelf(plays, self._shelf.load(), self._gap_minutes)
        return group_sessions(plays, self._gap_minutes, self._misfire_tracks)

    # -- writing ------------------------------------------------------------ #
    async def record(
        self, track: TurntableTrack, observed_at: Optional[datetime] = None
    ) -> tuple[bool, str]:
        """Fold one recognition into the history.

        Returns ``(is_new_play, cover_id)``. The bridge republishes the same
        recognition every few minutes while a side plays, so an unchanged track
        only pushes ``ended_at`` forward -- that is what makes durations
        measurable instead of producing a row per recognition. A different
        track, or the same one after ``gap_minutes`` of silence (you spun the
        record again), opens a new play.
        """
        now = observed_at or datetime.now(timezone.utc)
        key = cover_key(track.artist, track.album, track.title)
        latest = await self._db.fetchone(
            "SELECT id, signature, ended_at FROM plays ORDER BY started_at DESC, id DESC LIMIT 1"
        )
        if latest is not None and latest["signature"] == track.signature:
            since = now - _parse(latest["ended_at"])
            if since <= timedelta(minutes=self._gap_minutes):
                await self._db.execute(
                    "UPDATE plays SET ended_at = ? WHERE id = ?",
                    (_utc(now), latest["id"]),
                )
                return False, key

        await self._db.execute(
            """INSERT INTO plays
                   (started_at, ended_at, title, artist, album, year, label,
                    genre, signature, cover_id, confidence)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                _utc(now),
                _utc(now),
                track.title,
                track.artist,
                track.album,
                track.year,
                track.label,
                track.genre,
                track.signature,
                key,
                track.confidence,
            ),
        )
        return True, key

    async def has_cover(self, cover_id: str) -> bool:
        """Whether artwork for this album was already fetched and still exists."""
        row = await self._db.fetchone(
            "SELECT path FROM covers WHERE cover_id = ?", (cover_id,)
        )
        return row is not None and Path(row["path"]).exists()

    async def save_cover(
        self,
        cover_id: str,
        data: bytes,
        *,
        width: Optional[int] = None,
        height: Optional[int] = None,
        source: Optional[str] = None,
    ) -> None:
        """Write album art to disk and upsert its row."""
        self._covers_dir.mkdir(parents=True, exist_ok=True)
        path = self._covers_dir / f"{cover_id}.jpg"
        path.write_bytes(data)
        await self._db.execute(
            """INSERT INTO covers (cover_id, path, width, height, source, created_at)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(cover_id) DO UPDATE SET
                   path = excluded.path,
                   width = excluded.width,
                   height = excluded.height,
                   source = excluded.source""",
            (
                cover_id,
                str(path),
                width,
                height,
                source,
                _utc(datetime.now(timezone.utc)),
            ),
        )

    async def cover_bytes(self, cover_id: str) -> Optional[bytes]:
        """Cached artwork for an album, or ``None`` if we never resolved any."""
        row = await self._db.fetchone(
            "SELECT path FROM covers WHERE cover_id = ?", (cover_id,)
        )
        if row is None:
            return None
        path = Path(row["path"])
        return path.read_bytes() if path.exists() else None

    # -- reading ------------------------------------------------------------ #
    async def _plays_since(self, days: int) -> list[Play]:
        """Every play in the window, oldest first (grouping needs order)."""
        since = datetime.now(timezone.utc) - timedelta(days=days)
        rows = await self._db.fetchall(
            "SELECT * FROM plays WHERE ended_at >= ? ORDER BY started_at ASC, id ASC",
            (_utc(since),),
        )
        return [self._row_to_play(row) for row in rows]

    @staticmethod
    def _row_to_play(row: Any) -> Play:
        return Play(
            id=row["id"],
            started_at=_parse(row["started_at"]),
            ended_at=_parse(row["ended_at"]),
            title=row["title"],
            artist=row["artist"],
            album=row["album"],
            year=row["year"],
            label=row["label"],
            genre=row["genre"],
            signature=row["signature"],
            cover_id=row["cover_id"],
            confidence=row["confidence"],
        )

    async def history(
        self, days: int = 30, limit: int = 200, offset: int = 0
    ) -> list[dict]:
        """Raw per-track rows, newest first."""
        since = datetime.now(timezone.utc) - timedelta(days=days)
        rows = await self._db.fetchall(
            """SELECT * FROM plays WHERE ended_at >= ?
               ORDER BY started_at DESC, id DESC LIMIT ? OFFSET ?""",
            (_utc(since), limit, offset),
        )
        return [self._row_to_play(row).to_dict() for row in rows]

    async def sessions(
        self, days: int = 30, limit: int = 100, offset: int = 0
    ) -> list[dict]:
        """Album spins, newest first, each carrying its ordered tracks."""
        plays = await self._plays_since(days)
        grouped = self._group(plays)
        grouped.reverse()
        window = grouped[offset : offset + limit]
        return [session.to_dict() for session in window]

    async def now_playing(self) -> Optional[dict]:
        """The record currently spinning, or ``None``.

        Read straight from the open play, so the dashboard's live card costs no
        extra call to Home Assistant or the broker.
        """
        row = await self._db.fetchone(
            "SELECT * FROM plays ORDER BY started_at DESC, id DESC LIMIT 1"
        )
        if row is None:
            return None
        play = self._row_to_play(row)
        age = (datetime.now(timezone.utc) - play.ended_at).total_seconds()
        if age > NOW_PLAYING_STALE_SECONDS:
            return None

        # Re-derive the spin this track belongs to, so the card can show the
        # album context ("track 3 of A Momentary Lapse of Reason").
        recent = await self._plays_since(1)
        sessions = self._group(recent)
        current = sessions[-1] if sessions else None
        if current is not None and current.tracks[-1].id != play.id:
            current = None
        return {
            "play": play.to_dict(),
            "session": current.to_dict() if current else None,
            "track_number": len(current.tracks) if current else 1,
        }

    async def stats(self, days: int = 30) -> dict:
        """Listening summary for the window, counted in album spins.

        Albums rank by spins rather than by recognized tracks: counting tracks
        would let a 12-track record outrank a 6-track one you actually played
        more often.
        """
        plays = await self._plays_since(days)
        sessions = self._group(plays)

        per_day: dict[str, int] = {}
        artists: dict[str, dict] = {}
        albums: dict[str, dict] = {}
        listening_seconds = 0

        for session in sessions:
            day = session.started_at.astimezone(self._tz).strftime("%Y-%m-%d")
            per_day[day] = per_day.get(day, 0) + 1
            listening_seconds += session.duration_seconds

            if session.artist:
                entry = artists.setdefault(
                    session.artist.lower(),
                    {"label": session.artist, "value": 0, "seconds": 0},
                )
                entry["value"] += 1
                entry["seconds"] += session.duration_seconds

            if session.album:
                key = f"{(session.artist or '').lower()}|{session.album.lower()}"
                entry = albums.setdefault(
                    key,
                    {
                        "album": session.album,
                        "artist": session.artist,
                        "cover_id": session.cover_id,
                        "year": session.year,
                        "spins": 0,
                        "tracks": 0,
                        "seconds": 0,
                    },
                )
                entry["spins"] += 1
                entry["tracks"] += len(session.tracks)
                entry["seconds"] += session.duration_seconds

        # Fill gaps so the chart shows an unbroken run of days.
        today = datetime.now(self._tz).date()
        days_series = []
        for offset in range(days - 1, -1, -1):
            day = (today - timedelta(days=offset)).strftime("%Y-%m-%d")
            days_series.append({"label": day, "value": per_day.get(day, 0)})

        top_artists = sorted(
            artists.values(), key=lambda item: (-item["value"], item["label"])
        )
        top_albums = sorted(
            albums.values(), key=lambda item: (-item["spins"], -item["seconds"])
        )
        return {
            "days": days,
            "spins": len(sessions),
            "tracks": len(plays),
            "unique_albums": len(albums),
            "unique_artists": len(artists),
            "listening_seconds": listening_seconds,
            "per_day": days_series,
            "top_artists": top_artists[:8],
            "top_albums": top_albums[:12],
        }

    async def records(self) -> dict:
        """All-time figures: the odometer and the personal bests.

        Deliberately not windowed like :meth:`stats` -- a stylus odometer that
        reset when you changed the date filter would be no odometer at all, and
        a longest sitting is only interesting as a record that stands.
        """
        rows = await self._db.fetchall(
            "SELECT * FROM plays ORDER BY started_at ASC, id ASC"
        )
        plays = [self._row_to_play(row) for row in rows]
        sessions = self._group(plays)
        runs = group_listening(sessions, self._session_gap_minutes)

        listening_seconds = sum(session.duration_seconds for session in sessions)
        longest = max(runs, key=lambda run: run.duration_seconds, default=None)
        stylus_metres = listening_seconds * STYLUS_METRES_PER_SECOND
        return {
            "spins": len(sessions),
            "tracks": len(plays),
            "listening_seconds": listening_seconds,
            "stylus_metres": stylus_metres,
            "earth_percent": 100 * stylus_metres / EARTH_CIRCUMFERENCE_M,
            "since": plays[0].started_at.isoformat() if plays else None,
            "longest_session": longest.to_dict() if longest else None,
        }

    async def shelf_play_counts(self) -> dict[str, dict]:
        """How much each record on the shelf has actually been played.

        Keyed by shelf key, all-time. Grouping is the same query-time pass the
        timeline uses, so these counts agree with it by construction -- and, for
        the same reason, correcting the shelf corrects them retroactively.
        """
        rows = await self._db.fetchall(
            "SELECT * FROM plays ORDER BY started_at ASC, id ASC"
        )
        sessions = self._group([self._row_to_play(row) for row in rows])

        counts: dict[str, dict] = {}
        for session in sessions:
            if session.shelf_key is None:
                continue
            entry = counts.setdefault(
                session.shelf_key,
                {"spins": 0, "tracks": 0, "seconds": 0, "first": None, "last": None},
            )
            entry["spins"] += 1
            entry["tracks"] += len(session.tracks)
            entry["seconds"] += session.duration_seconds
            started, ended = session.started_at, session.ended_at
            if entry["first"] is None or started < entry["first"]:
                entry["first"] = started
            if entry["last"] is None or ended > entry["last"]:
                entry["last"] = ended

        return {
            key: {
                **entry,
                "first": entry["first"].isoformat() if entry["first"] else None,
                "last": entry["last"].isoformat() if entry["last"] else None,
            }
            for key, entry in counts.items()
        }
