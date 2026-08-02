"""Track-title matching against the cases from real listening (scratch)."""

from datetime import datetime, timedelta, timezone

from app.music.shelf import Shelf, ShelfRecord, resolve_shelf
from app.music.store import Play, group_sessions

GAP = 15
START = datetime(2026, 8, 1, 9, 0, tzinfo=timezone.utc)


def plays(rows):
    """Build plays three minutes apart from (title, artist, album) rows."""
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


def group(rows, shelf):
    items = plays(rows)
    resolve_shelf(items, shelf, GAP)
    return group_sessions(items, GAP, misfire_tracks=2)


def main() -> None:
    # The shelf as the catalogue filled it in.
    shelf = Shelf(
        [
            ShelfRecord(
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
            ),
            ShelfRecord(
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
            ),
        ]
    )

    # 1. The morning the user complained about: Shazam files two Queen tracks
    #    under other records, one of them credited to Bowie.
    queen_morning = [
        ("A Kind of Magic", "Queen", "A Kind of Magic"),
        ("Under Pressure", "Queen & David Bowie", "Hot Space"),
        ("Radio Ga Ga", "Queen", "The Works"),
        ("I Want It All", "Queen", "The Miracle"),
        ("Innuendo", "Queen", "Innuendo"),
    ]
    spins = group(queen_morning, shelf)
    assert len(spins) == 1, [(s.album, len(s.tracks)) for s in spins]
    assert spins[0].album == "Greatest Hits II", spins[0].album
    assert len(spins[0].tracks) == 5
    assert spins[0].cover_id == "shelf-queen greatest hits ii", spins[0].cover_id
    assert spins[0].year == "1991", spins[0].year
    print("ok  one Greatest Hits II spin, no Bowie record, shelf sleeve")

    # 2. Twin Peaks: every track reported as the Julee Cruise album, which the
    #    user does not own. Nothing names the soundtrack at all, so the album
    #    name is no help -- only the track list is.
    twin_peaks = [
        ("Falling", "Julee Cruise", "Floating Into the Night"),
        ("Laura Palmer's Theme", "Angelo Badalamenti", "Floating Into the Night"),
        ("Audrey's Dance", "Angelo Badalamenti", "Floating Into the Night"),
        ("The Nightingale", "Julee Cruise", "Floating Into the Night"),
    ]
    spins = group(twin_peaks, shelf)
    assert len(spins) == 1, [(s.album, len(s.tracks)) for s in spins]
    assert spins[0].album == "Twin Peaks", spins[0].album
    assert len(spins[0].tracks) == 4
    print("ok  a whole Twin Peaks side identified with no album name to go on")

    # 3. A record that is not on the shelf stays as Shazam reported it.
    unknown = [
        ("So What", "Miles Davis", "Kind of Blue"),
        ("Freddie Freeloader", "Miles Davis", "Kind of Blue"),
    ]
    spins = group(unknown, shelf)
    assert len(spins) == 1 and spins[0].album == "Kind of Blue", spins[0].album
    assert spins[0].shelf_key is None
    assert spins[0].cover_id == "cover-0"
    print("ok  an unlisted record is left exactly as reported")

    # 4. Two records in a row still separate, each with its own sleeve.
    both = queen_morning + twin_peaks
    spins = group(both, shelf)
    assert [s.album for s in spins] == ["Greatest Hits II", "Twin Peaks"], [
        s.album for s in spins
    ]
    assert spins[1].cover_id == "shelf-angelo badalamenti twin peaks"
    print("ok  consecutive records stay separate")

    print("\nAll matching checks passed")


if __name__ == "__main__":
    main()
