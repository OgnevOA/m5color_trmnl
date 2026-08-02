"""Seed a little listening history so the shelf tiles show play counts."""

import asyncio
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

DATA = Path("tmp/uicheck")
os.environ.update({"DATA_DIR": str(DATA)})

from app.db import Database  # noqa: E402
from app.home_assistant import TurntableTrack  # noqa: E402
from app.music.store import MUSIC_SCHEMA, MusicHistory  # noqa: E402

# What Shazam actually says, misfires and all.
SIDES = [
    [
        ("I Saw Her Standing There", "The Beatles", "Please Please Me"),
        ("Misery", "The Beatles", "1963-1966"),
        ("Anna (Go to Him)", "The Beatles", "Please Please Me"),
        ("Chains", "The Beatles", "Please Please Me"),
    ],
    [
        ("A Kind of Magic", "Queen", "A Kind of Magic"),
        ("Under Pressure", "Queen & David Bowie", "Hot Space"),
        ("Radio Ga Ga", "Queen", "The Works"),
        ("I Want It All", "Queen", "The Miracle"),
    ],
    [
        ("Falling", "Julee Cruise", "Floating Into the Night"),
        ("Laura Palmer's Theme", "Angelo Badalamenti", "Floating Into the Night"),
        ("Audrey's Dance", "Angelo Badalamenti", "Floating Into the Night"),
    ],
    [
        ("The Eve of the War", "Jeff Wayne", "The War of the Worlds"),
        ("Forever Autumn", "Jeff Wayne & Justin Hayward", "The War of the Worlds"),
        ("Thunder Child", "Jeff Wayne", "The War of the Worlds"),
    ],
    [
        ("Sadeness (Part I)", "Enigma", "MCMXC a.D."),
        ("Principles of Lust: Find Love", "Enigma", "MCMXC a.D."),
        ("Mea Culpa", "Enigma", "MCMXC a.D."),
    ],
]


async def main() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    music_dir = DATA / "global"
    music_dir.mkdir(parents=True, exist_ok=True)

    db = Database(music_dir / "music.db", schema=MUSIC_SCHEMA, migrate=False)
    await db.connect()
    history = MusicHistory(db, music_dir / "covers")

    now = datetime.now(timezone.utc)
    when = now - timedelta(days=9)
    for day, side in enumerate(SIDES):
        when = now - timedelta(days=9 - day * 2, hours=3)
        for title, artist, album in side:
            track = TurntableTrack(title=title, artist=artist, album=album)
            # Two recognitions per track, so plays have a measurable length.
            await history.record(track, when)
            await history.record(track, when + timedelta(minutes=3))
            when += timedelta(minutes=4)

    await db.close()
    print(f"seeded {sum(len(s) for s in SIDES)} plays across {len(SIDES)} sides")


if __name__ == "__main__":
    asyncio.run(main())
