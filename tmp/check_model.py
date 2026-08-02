"""Shelf model: JSON round-trip, text migration, track index (scratch)."""

import json
from pathlib import Path

from app.music.shelf import Shelf, ShelfFile, ShelfRecord

TMP = Path("tmp/shelfcheck")


def main() -> None:
    TMP.mkdir(parents=True, exist_ok=True)
    legacy = TMP / "shelf.txt"
    legacy.write_text(
        "# comment\n"
        "The Beatles - Please Please Me\n"
        "Queen - Greatest Hits II\n"
        "John Williams - Harry Potter and the Philosopher's Stone | "
        "Harry Potter and the Sorcerer's Stone\n",
        encoding="utf-8",
    )

    # 1. The line format still parses, and a ShelfFile pointed at it reads it.
    old = ShelfFile(legacy)
    assert len(old.load()) == 3, len(old.load())
    print("ok  line format still loads")

    # 2. Migration: save the old text into a JSON shelf.
    path = TMP / "shelf.json"
    if path.exists():
        path.unlink()
    shelf_file = ShelfFile(path)
    shelf_file.save(legacy.read_text(encoding="utf-8"))
    assert json.loads(path.read_text())["records"][0]["album"] == "Please Please Me"
    print("ok  migrated to JSON")

    # 3. Enrichment survives a text edit under the same key.
    records = list(shelf_file.load())
    records[1] = ShelfRecord(
        album="Greatest Hits II",
        artist="Queen",
        year=1991,
        tracks=("A Kind of Magic", "Under Pressure", "Radio Ga Ga"),
        alt_tracks=("Hammer to Fall",),
        label="Parlophone",
        format='2 x 12" Vinyl',
        discs=2,
        mb_release_group="152499ea-d489-386a-bfde-f632dcc950f3",
        has_cover=True,
    )
    shelf_file.write(records)

    reloaded = shelf_file.load()
    queen = reloaded.get("queen greatest hits ii")
    assert queen is not None and queen.year == 1991, queen
    assert queen.enriched and queen.art_id == "shelf-queen greatest hits ii"
    print("ok  JSON round-trip keeps the catalogue data")

    text = shelf_file.text()
    assert "Queen - Greatest Hits II" in text, text
    assert "| Harry Potter and the Sorcerer's Stone" in text, text
    shelf_file.save(text.replace("The Beatles - Please Please Me", "The Beatles - Help!"))
    after = shelf_file.load()
    assert after.get("queen greatest hits ii").tracks, "edit lost the track list"
    assert after.get("the beatles help") is not None, [r.key for r in after]
    assert after.get("the beatles please please me") is None
    print("ok  text edit renames without discarding track lists")

    # 4. The track index: one owner identifies, two are ambiguous.
    shelf = Shelf(
        [
            ShelfRecord(
                album="Greatest Hits II",
                artist="Queen",
                tracks=("Under Pressure", "Radio Ga Ga", "I Want It All"),
            ),
            ShelfRecord(
                album="Soundtrack From Twin Peaks",
                artist="Angelo Badalamenti",
                tracks=("Falling", "Laura Palmer's Theme", "Audrey's Dance"),
            ),
            ShelfRecord(album="Hot Space", artist="Queen", tracks=("Under Pressure",)),
        ]
    )
    assert shelf.match("Hot Space", "Queen & David Bowie", "Under Pressure").key == (
        "queen hot space"
    ), "album name should win when it names a shelf record"
    assert shelf.match("Floating Into the Night", "Julee Cruise", "Falling").album == (
        "Soundtrack From Twin Peaks"
    ), "track should identify when the album name means nothing"
    assert shelf.match("Whatever", "Someone", "Under Pressure") is None, (
        "a track on two owned records is ambiguous"
    )
    assert shelf.match("Whatever", "Someone", "Falling") is not None
    print("ok  track index identifies, and abstains when ambiguous")

    print("\nAll model checks passed")


if __name__ == "__main__":
    main()
