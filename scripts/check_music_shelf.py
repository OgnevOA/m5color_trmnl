"""Checks for the shelf: what a play is filed under, and what a lookup picks.

Run from the repository root, with no network and no server:

    PYTHONPATH=. python scripts/check_music_shelf.py

Three things worth guarding. Shazam names a record by whatever pressing it
matched, which for a vinyl collection is regularly the wrong one, so plays are
filed against the shelf by track title as much as by album name. The catalogue
picks one release out of a group full of promos and box sets. And the shelf
file carries all of that on disk, through a migration and through being edited
as text. All three fail quietly: nothing errors, the history just fills up with
records nobody owns. The cases below are the ones that actually went wrong.
"""

import json
import tempfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path

from app.music import catalogue
from app.music.catalogue import Candidate
from app.music.shelf import Shelf, ShelfFile, ShelfRecord, resolve_shelf
from app.music.store import Play, group_sessions

#: Minutes of silence that end a side.
GAP = 15
START = datetime(2026, 8, 1, 9, 0, tzinfo=timezone.utc)

QUEEN = ShelfRecord(
    album="Greatest Hits II",
    artist="Queen",
    year=1991,
    tracks=(
        "A Kind of Magic",
        "Under Pressure",
        "Radio Ga Ga",
        "I Want It All",
        "I Want to Break Free",
        "Innuendo",
        "It's a Hard Life",
        "Breakthru",
        "Who Wants to Live Forever",
        "Headlong",
        "The Miracle",
        "I'm Going Slightly Mad",
        "The Invisible Man",
        "Hammer to Fall",
        "Friends Will Be Friends",
        "The Show Must Go On",
        "One Vision",
    ),
    has_cover=True,
)

TWIN_PEAKS = ShelfRecord(
    album="Twin Peaks",
    artist="Angelo Badalamenti",
    year=1990,
    tracks=(
        "Twin Peaks Theme",
        "Laura Palmer's Theme",
        "Audrey's Dance",
        "The Nightingale",
        "Freshly Squeezed",
        "The Bookhouse Boys",
        "Into the Night",
        "Night Life in Twin Peaks",
        "Dance of the Dream Man",
        "Love Theme From Twin Peaks",
        "Falling",
    ),
    has_cover=True,
)


def plays(rows):
    """Plays three minutes apart from (title, artist, album) rows."""
    out = []
    for index, (title, artist, album) in enumerate(rows):
        start = START + timedelta(minutes=3 * index)
        out.append(
            Play(
                id=index + 1,
                started_at=start,
                ended_at=start + timedelta(minutes=2),
                title=title,
                artist=artist,
                album=album,
                cover_id=f"cover-{index}",
            )
        )
    return out


def spins(rows, shelf):
    items = plays(rows)
    resolve_shelf(items, shelf, GAP)
    return group_sessions(items, GAP, misfire_tracks=2)


def check_matching() -> None:
    shelf = Shelf([QUEEN, TWIN_PEAKS])

    # Shazam files two of these under other Queen records and credits a third
    # to Bowie. All five came off one side of Greatest Hits II.
    queen_morning = [
        ("A Kind of Magic", "Queen", "A Kind of Magic"),
        ("Under Pressure", "Queen & David Bowie", "Hot Space"),
        ("Radio Ga Ga", "Queen", "The Works"),
        ("I Want It All", "Queen", "The Miracle"),
        ("Innuendo", "Queen", "Innuendo"),
    ]
    played = spins(queen_morning, shelf)
    assert len(played) == 1, [(s.album, len(s.tracks)) for s in played]
    assert played[0].album == "Greatest Hits II", played[0].album
    assert len(played[0].tracks) == 5
    assert played[0].cover_id == "shelf-queen greatest hits ii", played[0].cover_id
    assert played[0].year == "1991", played[0].year
    print("ok  one Greatest Hits II spin, no Bowie record, shelf sleeve")

    # Every track here is reported as a Julee Cruise album the user does not
    # own. Nothing names the soundtrack, so only the track list can place it.
    twin_peaks = [
        ("Falling", "Julee Cruise", "Floating Into the Night"),
        ("Laura Palmer's Theme", "Angelo Badalamenti", "Floating Into the Night"),
        ("Audrey's Dance", "Angelo Badalamenti", "Floating Into the Night"),
        ("The Nightingale", "Julee Cruise", "Floating Into the Night"),
    ]
    played = spins(twin_peaks, shelf)
    assert len(played) == 1, [(s.album, len(s.tracks)) for s in played]
    assert played[0].album == "Twin Peaks", played[0].album
    assert len(played[0].tracks) == 4
    print("ok  a whole Twin Peaks side placed with no album name to go on")

    # A record that is not on the shelf must stay as Shazam reported it.
    unknown = [
        ("So What", "Miles Davis", "Kind of Blue"),
        ("Freddie Freeloader", "Miles Davis", "Kind of Blue"),
    ]
    played = spins(unknown, shelf)
    assert len(played) == 1 and played[0].album == "Kind of Blue", played[0].album
    assert played[0].shelf_key is None
    assert played[0].cover_id == "cover-0"
    print("ok  an unlisted record is left exactly as reported")

    played = spins(queen_morning + twin_peaks, shelf)
    assert [s.album for s in played] == ["Greatest Hits II", "Twin Peaks"], [
        s.album for s in played
    ]
    assert played[1].cover_id == "shelf-angelo badalamenti twin peaks"
    print("ok  two records back to back stay separate")

    # A track on two shelf records names neither of them on its own.
    both = Shelf([QUEEN, ShelfRecord(album="Hot Space", artist="Queen",
                                     tracks=("Under Pressure", "Body Language"))])
    assert both.match("Nowhere", None, "Under Pressure") is None
    assert both.match("Hot Space", "Queen", "Under Pressure").album == "Hot Space"
    print("ok  a track on two owned records stays ambiguous")


def check_ranking() -> None:
    """The order MusicBrainz answers in is not the order a collection wants."""
    # Searching "Greatest Hits II" answers with a 2008 repackaging first.
    found = [
        Candidate("a", "Greatest Hits II", "Queen", 2008, "Album"),
        Candidate("b", "Greatest Hits II", "Queen", 1991, "Album"),
        Candidate("c", "Greatest Hits II", "Various Artists", 1994, "Album"),
    ]
    best = min(enumerate(found), key=catalogue._rank("Greatest Hits II", "Queen"))[1]
    assert best.id == "b", best
    print("ok  the 1991 album beats its 2008 repackaging")

    # Searching a soundtrack answers with a promo single first.
    found = [
        Candidate("a", "Harry Potter and the Philosopher's Stone", "J. Williams",
                  2001, "Single"),
        Candidate("b", "Harry Potter and the Philosopher's Stone", "John Williams",
                  2001, "Album"),
    ]
    best = min(
        enumerate(found),
        key=catalogue._rank("Harry Potter and the Philosopher's Stone", "John Williams"),
    )[1]
    assert best.id == "b", best
    print("ok  the soundtrack beats the promo single")

    # Accepting a hit unasked attaches a track list, which decides what future
    # plays are filed under. A sequel or a second volume must not slip through.
    def ok(title, album, artist=None, credit=None):
        return catalogue.plausible(
            Candidate("x", title, credit or artist, None, "Album"), album, artist
        )

    assert ok("Doom (Original Game Soundtrack)", "Doom", "Mick Gordon")
    assert not ok("Doom Eternal", "Doom", "Mick Gordon")
    assert not ok("Greatest Hits II", "Greatest Hits", "Queen")
    assert not ok("Greatest Hits", "Greatest Hits II", "Queen")
    print("ok  Doom is not Doom Eternal, Greatest Hits is not Greatest Hits II")

    # The same record is routinely filed under a longer or shorter name than
    # the one on the shelf, in either direction.
    assert ok("Twin Peaks: Limited Event Series Soundtrack", "Twin Peaks")
    assert ok("Twin Peaks", "Twin Peaks Soundtrack")
    assert ok("Wish You Were Here", "Wish You Were Here (50th Anniversary Edition)")
    assert ok("Kind of Blue (Legacy Edition)", "Kind of Blue", "Miles Davis")
    assert not ok("Wish You Were Here", "Wish You Were Here Tonight")
    print("ok  a subtitle or an edition is the same record, a longer name is not")


def check_pressing() -> None:
    """Picking the record out of a release group full of things that are not."""

    def release(date, fmt, titles, discs=1):
        side = -(-len(titles) // discs)
        per = [titles[i : i + side] for i in range(0, len(titles), side)]
        return {
            "date": date,
            "media": [
                {"format": fmt, "tracks": [{"title": t} for t in side]}
                for side in per
            ],
        }

    album = tuple(f"Track {n}" for n in range(1, 15))
    releases = [
        release("2011-01-01", "CD", album),          # reissue, agrees
        release("1975-01-01", "Vinyl", album, 2),    # the record itself
        release("1975-06-01", "Vinyl", album),       # another pressing
        release("2020-01-01", "CD", album + tuple(f"Demo {n}" for n in range(9))),
        release("1975-01-01", "Vinyl", ("Track 1", "Track 2")),  # promo single
    ]
    chosen = catalogue._best_release(releases)
    assert catalogue._tracks(chosen) == album, catalogue._tracks(chosen)
    assert catalogue._year(chosen.get("date")) == 1975
    assert catalogue._format_label(chosen) == "2 x Vinyl", catalogue._format_label(chosen)
    print("ok  the 1975 vinyl beats the reissue, the box set and the promo")

    # Sides banded as one track each still count as the same record, so their
    # titles are worth keeping; the anniversary box is not.
    alt = catalogue._alt_tracks(releases, album)
    assert "Demo 1" not in alt, alt
    print("ok  the anniversary box does not leak into the track index")


def check_file() -> None:
    """The shelf on disk: migrated from text, and edited as text afterwards."""
    with tempfile.TemporaryDirectory() as tmp:
        legacy = Path(tmp) / "shelf.txt"
        legacy.write_text(
            "# comment\n"
            "The Beatles - Please Please Me\n"
            "Queen - Greatest Hits II\n"
            "John Williams - Harry Potter and the Philosopher's Stone | "
            "Harry Potter and the Sorcerer's Stone\n",
            encoding="utf-8",
        )
        assert len(ShelfFile(legacy).load()) == 3
        print("ok  the line format still loads")

        path = Path(tmp) / "shelf.json"
        shelf_file = ShelfFile(path)
        shelf_file.save(legacy.read_text(encoding="utf-8"))
        first = json.loads(path.read_text())["records"][0]
        assert first["album"] == "Please Please Me", first
        print("ok  a text shelf migrates to JSON")

        records = list(shelf_file.load())
        records[1] = replace(
            QUEEN,
            label="Parlophone",
            format='2 x 12" Vinyl',
            discs=2,
            mb_release_group="152499ea-d489-386a-bfde-f632dcc950f3",
        )
        shelf_file.write(records)
        queen = shelf_file.load().get("queen greatest hits ii")
        assert queen is not None and queen.year == 1991, queen
        assert queen.enriched and queen.art_id == "shelf-queen greatest hits ii"
        print("ok  a JSON round trip keeps what the catalogue filled in")

        # Editing as text must not throw away everything looked up since: the
        # text is only names, but the records behind those names are enriched.
        text = shelf_file.text()
        assert "| Harry Potter and the Sorcerer's Stone" in text, text
        shelf_file.save(
            text.replace("The Beatles - Please Please Me", "The Beatles - Help!")
        )
        after = shelf_file.load()
        assert after.get("queen greatest hits ii").tracks, "the edit lost the tracks"
        assert after.get("the beatles help") is not None, [r.key for r in after]
        assert after.get("the beatles please please me") is None
        print("ok  a text edit renames without discarding track lists")


def main() -> None:
    check_matching()
    check_ranking()
    check_pressing()
    check_file()
    print("\nAll shelf checks passed")


if __name__ == "__main__":
    main()
